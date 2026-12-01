# pulse.

Feed personale di notizie su macroeconomia, mercati, fisco, diritto e patrimonio, in stile social.

## Come funziona

- Ogni ora, dalle 6 alle 22, GitHub Actions esegue `scripts/update.py`. Lo script:
  1. legge le fonti in `scripts/sources.json` (istituzioni, testate italiane e internazionali, Google News, Reddit);
  2. raggruppa la stessa notizia riportata da più fonti e conta le conferme;
  3. fa scegliere all'AI (Gemini, piano gratuito) solo le notizie rilevanti e le trasforma in post: cosa è successo, perché conta, il concetto da imparare;
  4. una volta al giorno genera 3 quiz e una pillola formativa;
  5. aggiorna i numeri dei mercati e pubblica l'app su GitHub Pages.
- Senza chiave Gemini l'app funziona lo stesso, con titolo e sommario originali delle fonti.

## Affidabilità

- Ogni post ha il link alla fonte originale e l'elenco delle fonti che riportano la stessa notizia.
- Badge: "Fonte ufficiale" (BCE, Fed, Istat, Agenzia Entrate, Gazzetta Ufficiale…), "Confermata da N fonti", "Community · da verificare" per Reddit.
- L'AI ha l'istruzione di usare solo i fatti presenti nella fonte, senza aggiungere numeri o dettagli.

## Impostazioni

- Chiave AI: Settings → Secrets and variables → Actions → New repository secret → nome `GEMINI_API_KEY`.
- Modello (facoltativo): variabile `GEMINI_MODEL`, per esempio `gemini-2.5-flash`.
- Stato delle fonti: `data/sources_status.json` dice quali rispondono e quante notizie danno.
- Aggiungere o togliere una fonte: modificare `scripts/sources.json`.
