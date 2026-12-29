![Wallet Watch: an old Raspberry Pi that tells me what NFT traders are buying](docs/banner.jpg)

# Wallet Watch

A Telegram bot that watches NFT traders on OpenSea and tells you what they buy and sell, in plain words. It runs all day on an old Raspberry Pi.

## What it does

- **Worth it?** Send it an OpenSea link before you buy. It shows the price, the best offer, what you would lose if you changed your mind right away, warning signs, who made it and since when, and what your traders are doing. It tells contracts (staking, swap desks, pools) apart from real whales, shows a linked token and how it is doing, and what minters and your traders paid. It also gives you a ready question for Grok about the project's X account
- **Worth minting?** Send it a mint that is open or coming, free or paid. It shows every phase with its time and price, how many wallets are on the lists, how the dev's earlier collections sell today, and gives a separate verdict for the free and the paid phase
- **Shows your own buys**, usually within a minute or two where you trade often, with the price where you break even. It pings you when you get there
- **Watches your open offers** and tells you when one is accepted or outbid
- Messages you when a trader you follow buys, sells, lists or mints. It looks at each one every minute or two
- **Spots fake buys.** Some creators send NFTs to known wallets, so trackers think those traders bought. The bot reads the transaction and tells the story: who paid, how many wallets got one, and whether the money went straight back to the creator
- Tells you when several of them buy the same collection, with who, how many, at what price and when
- Reads your own public NFTs and warns you when a trader sells something you hold, or when its price moves 30%. What is worth over $5 is checked about every 10 minutes
- Saves each verdict with the price, then checks after 1, 3 and 7 days if it was right
- Answers questions like "what did NAME do yesterday" with every buy, sale, price and profit
- Counts two OpenSea profiles as one trader, if you tell it they are the same person
- Buttons instead of commands, in English or Greek

It only reads public data. It has no private keys and cannot buy, sell or move anything.

<img src="docs/messages.jpg" width="320" alt="Example of the bot's messages">

## What you need

- A Raspberry Pi, or any old computer with Linux that stays on (see below)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- An [OpenSea API key](https://docs.opensea.io/reference/api-keys)

## No Raspberry Pi?

An old laptop or desktop works too. The bot needs very little power.

- **Debian 11+, Ubuntu 22.04+, Linux Mint 21+, Raspberry Pi OS:** use the install steps below as they are
- **Fedora, Arch and others:** `setup.sh` will not work, because it uses `apt`. Install Python 3.9 or newer and `requests`, copy `.env.example` to `.env`, fill it in, then run `python3 wallet_watch_bot.py`

So far it has run on a real Raspberry Pi 3 B+. If you try it on something else, open an issue and tell me how it went.

## Install

On the Pi or your Linux machine, run these three lines:

```
git clone https://github.com/geokapo/wallet-watch.git
cd wallet-watch
bash setup.sh
```

It asks for your keys, checks the connection and starts the bot. It starts again by itself after a reboot.

Your keys stay in a file called `.env` on your own machine. Never upload that file.

## Settings

Most things have a button in the bot. The rest are in `.env`:

| Name | What it is |
|---|---|
| `TRADERS` | Who to follow on the first run, comma separated |
| `MY_PROFILE` | Your OpenSea name or address |
| `BUDGET_USD` | Highest price it suggests |
| `CHAINS` | Which OpenSea chains to watch |
| `BOT_LANG` | `en` or `el` |
| `MAX_REQUESTS_PER_HOUR` | Limit on OpenSea calls, 1200 by default. Lower it if you see 429 errors |
| `SHARED_KEY` | Set to `1` if another bot uses the same OpenSea key |
| `RPC_INK`, `RPC_BASE`… | Your own RPC for a chain, if the free public one is slow |

After a change, run `sudo systemctl restart wallet-watch`. For new keys, run `bash setup.sh reset`.

## How I made it

I had an old Raspberry Pi 3 B+ sitting unused, so I gave it a job. I built the bot with Claude. Setting up the Pi took 45 minutes, from the SD card to a running bot: write the system, connect from my browser, run the setup script. No monitor or keyboard on the Pi.

## Good to know

The verdicts come from fixed rules, not predictions. Other people's trades are not financial advice, and you can lose money on NFTs.

Built by [Tzo (@tzogirl)](https://x.com/tzogirl) with Claude. MIT license. Not affiliated with OpenSea, Telegram or Raspberry Pi.
