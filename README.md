![Wallet Watch: an old Raspberry Pi that tells me what NFT traders are buying](docs/banner.jpg)

# Wallet Watch

A Telegram bot that watches NFT traders on OpenSea and tells you what they buy and sell, in plain words. It runs all day on an old Raspberry Pi.

## What it does

- Messages you when a trader you follow buys, sells, lists or mints
- Checks a collection or a mint before you buy: send it the OpenSea link
- Spots fake buys, when a creator sends NFTs to known wallets
- Warns first about new projects: no offers, free mint, creator giveaways, an X account that is brand new or gone
- Watches your own NFTs and offers
- Shows what each buy cost with gas, and what you won or lost after fees when you sell
- A Today button: what you bought and sold, and your profit or loss right now
- Buttons instead of commands, in English or Greek

It only reads public data. It has no private keys and cannot buy, sell or move anything.

<img src="docs/messages.jpg" width="320" alt="Example of the bot's messages">

## The $11 lesson

My bot told me a trader I follow had bought 50 of a new NFT. I bought 10. Two days later the project's X account was gone and the collection had been renamed to "aaaaaaa".

The bot was right about the buy. It just didn't tell me the rest: those 50 cost him $46, under 1% of his wallet. The mint had been free. The project's X was 5 days old with 11 followers.

Now it says all that first, before the price.

## What you need

- A Raspberry Pi, or any old computer with Debian, Ubuntu or Linux Mint that stays on
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- An [OpenSea API key](https://docs.opensea.io/reference/api-keys)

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

After a change, run `sudo systemctl restart wallet-watch`. For new keys, run `bash setup.sh reset`.

## How I made it

I had an old Raspberry Pi 3 B+ sitting unused, so I gave it a job. I built the bot with Claude. Setting up the Pi took 45 minutes, from the SD card to a running bot: write the system, connect from my browser, run the setup script. No monitor or keyboard on the Pi.

## Good to know

The verdicts come from fixed rules, not predictions. Other people's trades are not financial advice, and you can lose money on NFTs.

Built by [Tzo (@tzogirl)](https://x.com/tzogirl) with Claude. MIT license. Not affiliated with OpenSea, Telegram or Raspberry Pi.
