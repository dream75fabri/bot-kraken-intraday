import os
import json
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
BUDGET_EUR = 35.0
RSI_PERIODO = 14
RSI_SOGLIA_BUY = 28.0
STOP_LOSS_INIZIALE = -0.015
TRAILING_ATTIVAZIONE = 0.010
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

def esegui_bot():
    ora_italia = datetime.now(ZoneInfo("Europe/Rome"))
    oggi_str = ora_italia.strftime('%Y-%m-%d')
    stato = carica_stato(oggi_str)

    print(f"=== CONTROLLO KRAKEN SOL/EUR ({ora_italia.strftime('%Y-%m-%d %H:%M')}) ===")

    ohlcv = exchange.fetch_ohlcv(SYMBOL, timeframe='15m', limit=100)
    df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
    df['rsi'] = calcola_rsi(df['close'], RSI_PERIODO)

    prezzo_attuale = float(df['close'].iloc[-1])
    rsi_attuale = float(df['rsi'].iloc[-1])

    bilancio = exchange.fetch_balance()
    eur_disponibili = float(bilancio['free'].get('EUR', 0.0))
    sol_posseduti = float(bilancio['free'].get('SOL', 0.0))
    valore_sol_eur = sol_posseduti * prezzo_attuale

    print(f"Prezzo SOL/EUR: {prezzo_attuale:.2f} € | RSI(14) 15m: {rsi_attuale:.2f}")
    print(f"Saldo: {eur_disponibili:.2f} € liberi | {sol_posseduti:.4f} SOL (~{valore_sol_eur:.2f} €)")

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
            if chiusura_serale:
                motivo = "Chiusura serale 22:00"
            elif trailing_scattato:
                motivo = f"Trailing Stop attivato (picco +{rendimento_picco*100:.2f}%)"
            else:
                motivo = "Stop Loss (-1.5%)"
                stato['stop_oggi'] += 1

            stato['prezzo_picco'] = 0.0
            salva_stato(stato)

            print(f">>> SEGNALE VENDITA ({motivo}): vendo {sol_posseduti:.4f} SOL")
            ordine = exchange.create_market_sell_order(SYMBOL, sol_posseduti)
            print(f"Ordine vendita eseguito: {ordine['id']}")
        else:
            stato_trailing = "ATTIVO" if rendimento_picco >= TRAILING_ATTIVAZIONE else "In attesa di +1.0%"
            print(f"Mantengo posizione | Trailing Stop: {stato_trailing}")

    else:
        stato['prezzo_picco'] = 0.0
        salva_stato(stato)

        if stato['stop_oggi'] >= MAX_STOP_GIORNALIERI:
            print(f"Pausa sicurezza: raggiunti {MAX_STOP_GIORNALIERI} Stop Loss oggi. Riprendo domani.")
            return

        if 8 <= ora_italia.hour < 21:
            if rsi_attuale < RSI_SOGLIA_BUY and eur_disponibili >= BUDGET_EUR:
                quantita_sol = round(BUDGET_EUR / prezzo_attuale, 4)
                stato['prezzo_picco'] = prezzo_attuale
                salva_stato(stato)
                print(f">>> SEGNALE ACQUISTO (RSI {rsi_attuale:.2f} < {RSI_SOGLIA_BUY}): compro {quantita_sol} SOL (~{BUDGET_EUR} €)")
                ordine = exchange.create_market_buy_order(SYMBOL, quantita_sol)
                print(f"Ordine acquisto eseguito: {ordine['id']}")
            else:
                print("Nessun segnale di ingresso (RSI non in ipervenduto).")
        else:
            print("Fuori fascia oraria operativa (08:00-21:00).")

if __name__ == "__main__":
    esegui_bot()
