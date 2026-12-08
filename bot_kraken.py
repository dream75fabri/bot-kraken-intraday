import os
import json
import time
import ccxt
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

exchange = ccxt.kraken({
    'apiKey': os.environ['KRAKEN_KEY'],
    'secret': os.environ['KRAKEN_SECRET'],
    'enableRateLimit': True,
})

SYMBOLS = ['SOL/EUR', 'ETH/EUR']
CAPITALE_INIZIALE = 100.0
BUDGET_BASE_EUR = 35.0
RSI_PERIODO = 14
RSI_SOGLIA_BUY = 29.0
MAX_STOP_GIORNALIERI = 2
FILE_STATO = 'stato_kraken.json'

def calcola_indicatori(df):
    delta = df['close'].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/RSI_PERIODO, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/RSI_PERIODO, adjust=False).mean()
    rs = gain / loss
    df['rsi'] = 100 - (100 / (1 + rs))
    df['ema200'] = df['close'].ewm(span=200, adjust=False).mean()

    high_low = df['high'] - df['low']
    high_close = (df['high'] - df['close'].shift()).abs()
    low_close = (df['low'] - df['close'].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df['atr'] = tr.ewm(alpha=1/14, adjust=False).mean()
    return df

def carica_stato(oggi_str):
    if os.path.exists(FILE_STATO):
        try:
            with open(FILE_STATO, 'r') as f:
                stato = json.load(f)
                if stato.get('data') == oggi_str:
                    return stato
        except Exception:
            pass
    return {'data': oggi_str, 'stop_oggi': 0, 'prezzo_picco': 0.0}

def salva_stato(stato):
    with open(FILE_STATO, 'w') as f:
        json.dump(stato, f)

def calcola_budget_dinamico(eur_disponibili):
    profitto_accumulato = max(0.0, eur_disponibili - CAPITALE_INIZIALE)
    budget_teorico = BUDGET_BASE_EUR + profitto_accumulato
    return round(min(budget_teorico, eur_disponibili * 0.90), 2)

def esegui_limit_o_market(symbol, side, quantita, prezzo_rif):
    """Tenta un ordine Limit Maker (0.40% fee) per 20 secondi; se non eseguito, passa a Market."""
    try:
        ticker = exchange.fetch_ticker(symbol)
        if side == 'buy':
            prezzo_limit = round(float(ticker['bid'] or prezzo_rif), 2)
            ordine = exchange.create_limit_buy_order(symbol, quantita, prezzo_limit, {'postOnly': True})
        else:
            prezzo_limit = round(float(ticker['ask'] or prezzo_rif), 2)
            ordine = exchange.create_limit_sell_order(symbol, quantita, prezzo_limit, {'postOnly': True})

        print(f"[{symbol}] Ordine Limit Maker ({side}) a {prezzo_limit:.2f} € (ID: {ordine['id']}). Attendo 20s...")
        time.sleep(20)

        stato_ord = exchange.fetch_order(ordine['id'], symbol)
        if stato_ord['status'] == 'closed':
            print(f"[{symbol}] Ordine Limit Maker eseguito al 100% con commissione ridotta!")
            return stato_ord

        exchange.cancel_order(ordine['id'], symbol)
        residuo = round(quantita - float(stato_ord.get('filled', 0.0)), 5)
        if residuo > 0.001:
            print(f"[{symbol}] Limit non completato in 20s, eseguo residuo ({residuo}) a Market...")
            if side == 'buy':
                return exchange.create_market_buy_order(symbol, residuo)
            else:
                return exchange.create_market_sell_order(symbol, residuo)
        return stato_ord
    except Exception as e:
        print(f"[{symbol}] Fallback a Market per sicurezza ({e})")
        if side == 'buy':
            return exchange.create_market_buy_order(symbol, quantita)
        else:
            return exchange.create_market_sell_order(symbol, quantita)

def esegui_bot():
    ora_italia = datetime.now(ZoneInfo("Europe/Rome"))
    oggi_str = ora_italia.strftime('%Y-%m-%d')
    stato = carica_stato(oggi_str)

    print(f"=== CONTROLLO KRAKEN PRO MULTI-ASSET ({ora_italia.strftime('%Y-%m-%d %H:%M')}) ===")

    # Pulizia eventuali ordini aperti rimasti appesi
    for sym in SYMBOLS:
        try:
            for o in exchange.fetch_open_orders(sym):
                exchange.cancel_order(o['id'], sym)
        except Exception:
            pass

    bilancio = exchange.fetch_balance()
    eur_disponibili = float(bilancio['free'].get('EUR', 0.0))
    budget_attuale = calcola_budget_dinamico(eur_disponibili)

    dati_mercato = {}
    posizione_aperta = None

    for sym in SYMBOLS:
        asset = sym.split('/')[0]
        ohlcv = exchange.fetch_ohlcv(sym, timeframe='15m', limit=220)
        df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        df = calcola_indicatori(df)

        prezzo = float(df['close'].iloc[-1])
        rsi_ora = float(df['rsi'].iloc[-1])
        rsi_prec = float(df['rsi'].iloc[-2])
        ema200 = float(df['ema200'].iloc[-1])
        atr = float(df['atr'].iloc[-1])
        atr_pct = atr / prezzo

        qty = float(bilancio['free'].get(asset, 0.0))
        valore_eur = qty * prezzo

        dati_mercato[sym] = {
            'asset': asset, 'prezzo': prezzo, 'rsi_ora': rsi_ora, 'rsi_prec': rsi_prec,
            'ema200': ema200, 'atr_pct': atr_pct, 'qty': qty, 'valore_eur': valore_eur
        }

        dist_ema = ((prezzo - ema200) / ema200) * 100
        print(f"{sym}: {prezzo:.2f} € | RSI: {rsi_ora:.2f} (prec {rsi_prec:.2f}) | EMA200: {dist_ema:+.2f}% | ATR: {atr_pct*100:.2f}%")

        if valore_eur > 10.0 and posizione_aperta is None:
            posizione_aperta = sym

    print(f"Saldo EUR: {eur_disponibili:.2f} € | Quota operativa calcolata: {budget_attuale:.2f} €")

    # 1. GESTIONE POSIZIONE APERTA
    if posizione_aperta:
        sym = posizione_aperta
        d = dati_mercato[sym]
        prezzo_attuale = d['prezzo']
        qty_posseduta = d['qty']

        trades = exchange.fetch_my_trades(sym, limit=5)
        acquisti = [t for t in trades if t['side'] == 'buy']
        prezzo_acquisto = float(acquisti[-1]['price']) if acquisti else prezzo_attuale

        picco = max(stato.get('prezzo_picco', 0.0), prezzo_acquisto, prezzo_attuale)
        stato['prezzo_picco'] = picco
        salva_stato(stato)

        # Parametri dinamici adattati alla volatilità (ATR)
        stop_loss_din = -min(max(d['atr_pct'] * 2.2, 0.013), 0.022)
        trailing_att_din = min(max(d['atr_pct'] * 3.2, 0.020), 0.032)
        trailing_dist_din = min(max(d['atr_pct'] * 0.9, 0.005), 0.009)

        rendimento_attuale = (prezzo_attuale - prezzo_acquisto) / prezzo_acquisto
        rendimento_picco = (picco - prezzo_acquisto) / prezzo_acquisto
        ritracciamento_da_picco = (picco - prezzo_attuale) / picco

        print(f"[{sym}] Acquisto: {prezzo_acquisto:.2f} € | Picco: {picco:.2f} € (+{rendimento_picco*100:.2f}%) | Rend. attuale: {rendimento_attuale*100:.2f}%")
        print(f"[{sym}] Soglie ATR -> Stop Loss: {stop_loss_din*100:.2f}% | Trailing att: +{trailing_att_din*100:.2f}% (dist -{trailing_dist_din*100:.2f}%)")

        chiusura_serale = ora_italia.hour >= 22
        stop_loss_scattato = rendimento_attuale <= stop_loss_din
        trailing_scattato = (rendimento_picco >= trailing_att_din) and (ritracciamento_da_picco >= trailing_dist_din)

        if chiusura_serale or stop_loss_scattato or trailing_scattato:
            stato['prezzo_picco'] = 0.0
            if trailing_scattato:
                motivo = f"Trailing Stop attivato (picco +{rendimento_picco*100:.2f}%)"
                salva_stato(stato)
                print(f">>> [{sym}] VENDITA ({motivo}): vendo {qty_posseduta}")
                ordine = esegui_limit_o_market(sym, 'sell', qty_posseduta, prezzo_attuale)
            else:
                motivo = "Chiusura serale 22:00" if chiusura_serale else f"Stop Loss ({stop_loss_din*100:.2f}%)"
                if stop_loss_scattato:
                    stato['stop_oggi'] += 1
                salva_stato(stato)
                print(f">>> [{sym}] VENDITA IMMEDIATA ({motivo}): vendo {qty_posseduta}")
                ordine = exchange.create_market_sell_order(sym, qty_posseduta)
            print(f"Ordine vendita completato: {ordine['id']}")
        else:
            stato_tr = "ATTIVO" if rendimento_picco >= trailing_att_din else f"In attesa di +{trailing_att_din*100:.2f}%"
            print(f"[{sym}] Mantengo posizione | Trailing Stop: {stato_tr}")

    # 2. RICERCA NUOVO INGRESSO SU SOL/EUR O ETH/EUR
    else:
        stato['prezzo_picco'] = 0.0
        salva_stato(stato)

        if stato['stop_oggi'] >= MAX_STOP_GIORNALIERI:
            print(f"Pausa sicurezza: raggiunti {MAX_STOP_GIORNALIERI} Stop Loss oggi. Riprendo domani.")
            return

        if 8 <= ora_italia.hour < 21:
            candidati = []
            for sym, d in dati_mercato.items():
                trend_ok = d['prezzo'] >= (d['ema200'] * 0.965)  # Evita crolli profondi > -3.5% sotto EMA200
                rimbalzo_rsi = (d['rsi_ora'] < RSI_SOGLIA_BUY) and (d['rsi_ora'] >= d['rsi_prec'] - 0.5)
                if trend_ok and rimbalzo_rsi:
                    candidati.append((d['rsi_ora'], sym, d))

            if candidati and budget_attuale >= 15.0:
                candidati.sort(key=lambda x: x[0])  # Sceglie la cripto con RSI più basso (miglior rimbalzo)
                _, sym_scelto, d = candidati[0]
                quantita = round(budget_attuale / d['prezzo'], 5)
                stato['prezzo_picco'] = d['prezzo']
                salva_stato(stato)
                print(f">>> SEGNALE ACQUISTO SU {sym_scelto} (RSI {d['rsi_ora']:.2f} | Trend OK): compro {quantita} (~{budget_attuale:.2f} €)")
                ordine = esegui_limit_o_market(sym_scelto, 'buy', quantita, d['prezzo'])
                print(f"Ordine acquisto completato: {ordine['id']}")
            else:
                print("Nessun segnale valido su SOL/EUR o ETH/EUR (attendo ipervenduto con trend sano).")
        else:
            print("Fuori fascia oraria operativa (08:00-21:00).")

if __name__ == "__main__":
    esegui_bot()
