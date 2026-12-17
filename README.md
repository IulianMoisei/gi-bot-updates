# Guild Bot / Trade Shop Updates

Public release channel for the Guild Bot and Trade Shop. Do not upload bot databases, tokens, `.env` files, or player data.

## Connect the Windows updater

Create `Колодец/Гильдейский бот/updates/github_repo.txt` containing exactly:

```text
IulianMoisei/gi-bot-updates
```

Install the existing one-command GitHub updater first. In the guild bot's private messages, the authorized Coder can then send `/обновить` to download the newest published GitHub Release.

## Publish a new version

1. Place reviewed changed source modules in `patches/current/` (**no secrets, passwords, databases, or personal data**).
2. Commit those source files.
3. Finally, commit `patches/current/release.json`, e.g.:

```json
{"version":"2026.12.17.1","files":["guild_bank_list.py"]}
```

Updating that JSON triggers GitHub Actions to validate the listed files, assemble a manifest with SHA-256 digests, and publish one ZIP in GitHub Releases. Each version must have a new unique version string; existing releases are never overwritten.

**Note:** a message in ChatGPT alone does not publish to GitHub. The revised patch still has to be uploaded/committed via a connected GitHub integration or through another authorized publishing flow. Likewise, GitHub Releases must contain an actual update before the bot can download anything. The updater should validate successful restart and keep rollback backups.

Source patches in this public repository will be public. Never commit the entire bot directory.
