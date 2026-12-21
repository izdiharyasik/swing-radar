# Interactive Brokers bot: set-up (about 20 minutes, then a wait)

The IBKR bot runs the same Swing Radar plan as the Trading 212 bot, from GitHub Actions, with **no gateway and no daily login**. It uses IBKR's Web API with OAuth 1.0a through the [IBind](https://github.com/Voyz/ibind) library. Start with the **paper** account. The bot refuses to trade a real-money account unless you set `IBKR_ENV=live`.

**Before you start:** OAuth needs an **IBKR Pro** account. Lite accounts can't use it. Check under Settings → Account Settings → Account Type, and switch if needed.

## 1. Make your keys (5 min)

On Windows, open **Git Bash** in this folder and run:

```
bash tools/ibkr_make_keys.sh
```

This makes an `ibkr-keys/` folder holding 2 private keys, 2 public keys, `dhparam.pem`, and `dh_prime.txt`. **Never upload the private keys anywhere except GitHub secrets.** They can trade your account.

## 2. Register the keys with IBKR (10 min)

1. Log in to the **paper** account at https://ndcdyn.interactivebrokers.com/sso/Login?action=OAUTH&RL=1&ip2loc=US. IBKR support recommends this US domain for OAuth set-up, even for UK accounts. Use your paper username, not your live one.
2. Accept the terms. On the OAuth page:
   - **Consumer Key:** make up 9 capital letters (for example `SWINGRDRZ`), then click **Save Key**.
   - **Public Signing Key:** upload `public_signature.pem`.
   - **Public Encryption Key:** upload `public_encryption.pem`.
   - **Diffie-Hellman Parameters:** upload `dhparam.pem`.
3. Click **Generate Token** and copy the **Access Token** and **Access Token Secret** straight away. They are never shown again.
4. Switch on **Enable OAuth Access** at the top.

**Then wait.** IBKR activates new consumer keys after its weekend server restart. Users report anywhere from a day to two weeks.

## 3. Add six GitHub secrets (3 min)

In this repo, go to **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
|---|---|
| `IBKR_CONSUMER_KEY` | your 9 letters |
| `IBKR_ACCESS_TOKEN` | from step 2 |
| `IBKR_ACCESS_TOKEN_SECRET` | from step 2 |
| `IBKR_DH_PRIME` | the contents of `ibkr-keys/dh_prime.txt` |
| `IBKR_SIGNATURE_KEY` | the whole contents of `private_signature.pem`, including the BEGIN/END lines |
| `IBKR_ENCRYPTION_KEY` | the whole contents of `private_encryption.pem` |

Once they're in GitHub, delete `ibkr-keys/` from your computer, or keep it in a password manager.

## 4. Test the connection (1 min)

Go to **Actions → IBKR connection test → Run workflow**. It logs in, reads the account, looks up AAPL and previews a 1-share order. **It places nothing.** Everything ticked ✓ means you're done: from the next weekday run, the daily job trades the paper account.

| You see | Meaning |
|---|---|
| `401` / `invalid consumer` | The key isn't active yet (wait for the weekend restart), or a secret was pasted wrong |
| `403` while uploading `dhparam.pem` | Line endings. Re-run the script in Git Bash and upload again |
| `Refusing to trade` | That's a real-money account. Use the paper login, or set `IBKR_ENV=live` deliberately |

## Settings

`MAX_OPEN` (default 5) is shared with the Trading 212 bot. Risk has its own variable, `IBKR_RISK_GBP`, so a bigger paper size never touches your real-money bot (if unset, it uses `RISK_GBP`, default £10). Shares are whole, so a £10 risk on a $40 stop gives 0 shares and the bot skips it. On the paper account, set `IBKR_RISK_GBP` to around 50 to get a realistic number of trades. **Don't raise `RISK_GBP` for this**: that's the Trading 212 bot's real money.

The bot's book is saved in `docs/bot_ibkr.json` and every action in `docs/trades_ibkr.csv`. The repo is public, so those files are public too. Bear that in mind before going live.

*Educational tool. Not financial advice. Capital at risk. The IBKR Web API and IBind are third-party software. IBind's OAuth code relies on the unmaintained pyCrypto approach that IBKR supplied, so treat the keys as trading credentials.*
