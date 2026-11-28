# AI Checker Humanizer for Sublime Text

Check selected text for AI writing in Sublime Text 4, or rewrite it in place with the <a href="https://aicheckerhumanizer.com/">AI humanizer</a> from AI Checker Humanizer. Both commands use your own API key.

## What it does

- **AI Checker Humanizer: Check Selection for AI** sends the selected text. When there's enough text for a verdict, it shows an AI score from 0 to 100 and a label: Likely AI-written, Mixed or Likely human-written; otherwise it tells you why there's no verdict. In English and Portuguese, sentences that look AI-written are highlighted (red for likely AI, orange for suspicious). Spanish and French get a verdict for the text as a whole.
- **AI Checker Humanizer: Humanize Selection** rewrites the selected text and replaces it with the result in one edit, so Undo brings the original back. You can keep editing elsewhere in the file while it runs. If the selected text itself was edited, or the file was closed, the file isn't touched and the rewrite is copied to your clipboard instead.
- **AI Checker Humanizer: Show API Credit Balance** shows how many credits you have left.
- **AI Checker Humanizer: Clear AI Highlights** removes the highlights.

Everything is in the Command Palette. The package adds no key bindings and no context menu entries; bind the commands yourself if you like (`ach_check_selection`, `ach_humanize_selection`). With several selections, only the first non-empty one is used.

A verdict needs at least 150 words of English, or 200 words of Spanish, Portuguese or French. One check takes up to 10,000 words and one rewrite up to 3,000.

For English selections of 150 words or more, our detector checks the rewrite before it comes back. If the detector doesn't rate it as likely human, the file stays as it was and no credits are used.

## Get an API key

1. Sign in at [aicheckerhumanizer.com](https://aicheckerhumanizer.com/) with Google or a code sent to your email.
2. On your [account page](https://aicheckerhumanizer.com/account#api), create an API key. It starts with `ach_live_` and is shown only once.
3. In Sublime Text, run **Preferences: AI Checker Humanizer Settings** and put the key in `api_key`.

Your first key comes with 5,000 trial credits for 30 days if your email is verified and isn't a disposable address. That's enough for about 1,000 words of rewriting, or 5,000 words of checks.

## Pricing

API credits are prepaid and separate from the website's plans. They last 12 months.

| Pack | Price | Credits |
|---|---|---|
| Starter | $10 | 250,000 |
| Growth | $50 | 1,500,000 (+20%) |
| Scale | $200 | 6,500,000 (+30%) |

A check costs 1 credit per scored word, and only when it returns a verdict. A rewrite costs 5 credits per original word of each chunk that was rewritten; chunks shorter than 10 words count as 10. Chunks that fail or come back unchanged cost nothing. With the Starter pack that works out to $0.04 per 1,000 words checked and $0.20 per 1,000 words rewritten. Current prices are on the [pricing page](https://aicheckerhumanizer.com/pricing#api).

## Settings

```jsonc
{
  "api_key": "",          // your ach_live_ key
  "mode": "standard",     // standard, academic, casual or concise
  "strength": "medium"    // light, medium or heavy
}
```

`strength` sets how much the wording changes. English rewrites that our detector checks ignore it and use `mode`. The key is stored in plain text in your user settings file (`Packages/User/AI Checker Humanizer.sublime-settings`). Leave that file out if you share or sync your settings.

## Privacy

- The package connects to `https://aicheckerhumanizer.com/api/v1` only when you run one of its commands. A check sends only the selected text; a rewrite sends the selected text with your mode and strength. Every request carries your API key. Nothing else from the file is sent.
- No telemetry, no analytics.
- What happens on our side is set out in the [privacy policy](https://aicheckerhumanizer.com/privacy): text sent for a check isn't stored in our database; a rewrite can be fetched for about 70 minutes, and its encrypted text is deleted at the next cleanup after that; for each request we keep the time, the key ID, the word count, the credits charged and our processing cost, without any text, for 90 days. The text is processed by the model providers behind our engine, which don't train on it; the policy names them.
- The full details are in our [privacy policy](https://aicheckerhumanizer.com/privacy).

## Install

With Package Control: run **Package Control: Install Package** and pick "AI Checker Humanizer".

## Development

Tests for the API client run with plain Python:

```sh
python3 -m unittest discover -s tests
```

The API is documented at [aicheckerhumanizer.com/docs/api](https://aicheckerhumanizer.com/docs/api). Questions and bug reports: [GitHub issues](https://github.com/supertj/aicheckerhumanizer-sublime/issues) or support@aicheckerhumanizer.com.

## License

MIT
