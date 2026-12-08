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

SYMBOL = 'SOL/EUR'
CAPITALE_INIZIALE = 100.0
BUDGET_BASE_EUR = 35.0
RSI_PERIODO = 14
RSI_SOGLIA_BUY = 28.0
STOP_LOSS_INIZIALE = -0.015
TRAILING_ATTIVAZIONE = 0.022
TRAILING_DISTANZA = 0.006
MAX_STOP_GIORNALIERI = 2
FILE_STATO = 'stato_kraken.json'

def calcola_rsi(serie, periodo=14):
    delta = serie.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/periodo, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/periodo, adjust=False).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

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
    """Usa 35 € base + il 100% dei profitti sopra i 100 € (con tetto max al 90% del saldo)."""
    profitto_accumulato = max(0.0, eur_disponibili - CAPITALE_INIZIALE)
    budget_teorico = BUDGET_BASE_EUR + profitto_accumulato
    return round(min(budget_teorico, eur_disponibili * 0.90), 2)

def esegui_limit_o_market(side, quantita, prezzo_rif):
    """Tenta un ordine Limit Maker (0.40% fee) per 20 secondi; se non eseguito, passa a Market."""
    try:
        ticker = exchange.fetch_ticker(SYMBOL)
        if side == 'buy':
            prezzo_limit = round(float(ticker['bid'] or prezzo_rif), 2)
            ordine = exchange.create_limit_buy_order(SYMBOL, quantita, prezzo_limit, {'postOnly': True})
        else:
            prezzo_limit = round(float(ticker['ask'] or prezzo_rif), 2)
            ordine = exchange.create_limit_sell_order(SYMBOL, quantita, prezzo_limit, {'postOnly': True})

        print(f"Ordine Limit Maker ({side}) inserito a {prezzo_limit:.2f} € (ID: {ordine['id']}). Attendo 20s...")
        time.sleep(20)

        stato_ord = exchange.fetch_order(ordine['id'], SYMBOL)
        if stato_ord['status'] == 'closed':
            print("Ordine Limit Maker eseguito al 100% con commissione ridotta!")
            return stato_ord

        exchange.cancel_order(ordine['id'], SYMBOL)
        residuo = round(quantita - float(stato_ord.get('filled', 0.0)), 4)
        if residuo > 0.01:
            print(f"Limit non completato in 20s, eseguo residuo ({residuo} SOL) a Market...")
            if side == 'buy':
                return exchange.create_market_buy_order(SYMBOL, residuo)
            else:
                return exchange.create_market_sell_order(SYMBOL, residuo)
        return stato_ord
    except Exception as e:
        print(f"Fallback a Market per sicurezza ({e})")
        if side == 'buy':
            return exchange.create_market_buy_order(SYMBOL, quantita)
        else:
            return exchange.create_market_sell_order(SYMBOL, quantita)

def esegui_bot():
    ora_italia = datetime.now(ZoneInfo("Europe/Rome"))
    oggi_str = ora_italia.strftime('%Y-%m-%d')
    stato = carica_stato(oggi_str)

    print(f"=== CONTROLLO KRAKEN SOL/EUR ({ora_italia.strftime('%Y-%m-%d %H:%M')}) ===")

    try:
        ordini_aperti = exchange.fetch_open_orders(SYMBOL)
        for o in ordini_aperti:
            exchange.cancel_order(o['id'], SYMBOL)
    except Exception:
        pass

    ohlcv = exchange.fetch_ohlcv(SYMBOL, timeframe='15m', limit=100)
    df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
    df['rsi'] = calcola_rsi(df['close'], RSI_PERIODO)

    prezzo_attuale = float(df['close'].iloc[-1])
    rsi_attuale = float(df['rsi'].iloc[-1])

    bilancio = exchange.fetch_balance()
    eur_disponibili = float(bilancio['free'].get('EUR', 0.0))
    sol_posseduti = float(bilancio['free'].get('SOL', 0.0))
    valore_sol_eur = sol_posseduti * prezzo_attuale
    budget_attuale = calcola_budget_dinamico(eur_disponibili)

    print(f"Prezzo SOL/EUR: {prezzo_attuale:.2f} € | RSI(14) 15m: {rsi_attuale:.2f}")
    print(f"Saldo: {eur_disponibili:.2f} € liberi | {sol_posseduti:.4f} SOL (~{valore_sol_eur:.2f} €)")
    print(f"Quota operativa calcolata: {budget_attuale:.2f} € (35 € base + profitti sopra 100 €)")

    if valore_sol_eur > 10.0:
        trades = exchange.fetch_my_trades(SYMBOL, limit=5)
        acquisti = [t for t in trades if t['side'] == 'buy']
        prezzo_acquisto = float(acquisti[-1]['price']) if acquisti else prezzo_attuale

        picco = max(stato.get('prezzo_picco', 0.0), prezzo_acquisto, prezzo_attuale)
        stato['prezzo_picco'] = picco
        salva_stato(stato)

        rendimento_attuale = (prezzo_attuale - prezzo_acquisto) / prezzo_acquisto
        rendimento_picco = (picco - prezzo_acquisto) / prezzo_acquisto
        ritracciamento_da_picco = (picco - prezzo_attuale) / picco

        print(f"Acquisto: {prezzo_acquisto:.2f} € | Picco: {picco:.2f} € (+{rendimento_picco*100:.2f}%)")
        print(f"Rendimento attuale: {rendimento_attuale*100:.2f}%")

        chiusura_serale = ora_italia.hour >= 22
        stop_loss_scattato = rendimento_attuale <= STOP_LOSS_INIZIALE
        trailing_scattato = (rendimento_picco >= TRAILING_ATTIVAZIONE) and (ritracciamento_da_picco >= TRAILING_DISTANZA)

        if chiusura_serale or stop_loss_scattato or trailing_scattato:
            stato['prezzo_picco'] = 0.0
            if trailing_scattato:
                motivo = f"Trailing Stop attivato (picco +{rendimento_picco*100:.2f}%)"
                salva_stato(stato)
                print(f">>> SEGNALE VENDITA ({motivo}): vendo {sol_posseduti:.4f} SOL")
                ordine = esegui_limit_o_market('sell', sol_posseduti, prezzo_attuale)
            else:
                motivo = "Chiusura serale 22:00" if chiusura_serale else "Stop Loss (-1.5%)"
                if stop_loss_scattato:
                    stato['stop_oggi'] += 1
                salva_stato(stato)
                print(f">>> SEGNALE VENDITA IMMEDIATA ({motivo}): vendo {sol_posseduti:.4f} SOL")
                ordine = exchange.create_market_sell_order(SYMBOL, sol_posseduti)
            print(f"Ordine vendita completato: {ordine['id']}")
        else:
            stato_trailing = "ATTIVO" if rendimento_picco >= TRAILING_ATTIVAZIONE else "In attesa di +2.2%"
            print(f"Mantengo posizione | Trailing Stop: {stato_trailing}")

    else:
        stato['prezzo_picco'] = 0.0
        salva_stato(stato)

        if stato['stop_oggi'] >= MAX_STOP_GIORNALIERI:
            print(f"Pausa sicurezza: raggiunti {MAX_STOP_GIORNALIERI} Stop Loss oggi. Riprendo domani.")
            return

        if 8 <= ora_italia.hour < 21:
            if rsi_attuale < RSI_SOGLIA_BUY and budget_attuale >= 15.0:
                quantita_sol = round(budget_attuale / prezzo_attuale, 4)
                stato['prezzo_picco'] = prezzo_attuale
                salva_stato(stato)
                print(f">>> SEGNALE ACQUISTO (RSI {rsi_attuale:.2f} < {RSI_SOGLIA_BUY}): compro {quantita_sol} SOL (~{budget_attuale:.2f} €)")
                ordine = esegui_limit_o_market('buy', quantita_sol, prezzo_attuale)
                print(f"Ordine acquisto completato: {ordine['id']}")
            else:
                print("Nessun segnale di ingresso (RSI non in ipervenduto).")
        else:
            print("Fuori fascia oraria operativa (08:00-21:00).")

if __name__ == "__main__":
    esegui_bot()
