# Security policy

## Supported versions

Only the latest release gets security fixes. To stay current, update Gut Check in the Marketplace, or in HACS before Home Assistant 2026.11.

## Reporting a vulnerability

Report it privately through GitHub: <https://github.com/funkadelic/ha-gutcheck/security/advisories/new>. Please don't open a public issue for a suspected vulnerability.

Include your Gut Check and Home Assistant versions, the steps to reproduce it, and what happened. Remove your TypeSafe AI key from any logs or captures first.

One person maintains Gut Check in their spare time, so there is no guaranteed response or fix time.

## Known limits

These are part of how Gut Check works, so they don't need a report:

- **Some details leave your network.** Gut Check sends short descriptions of devices and entities to TypeSafe AI, and some of them include names. [What gets sent, and what does not](README.md#what-gets-sent-and-what-does-not) covers each check.
- **Your API key is stored in Home Assistant.** Home Assistant's own storage is not encrypted. Anyone who can read your Home Assistant configuration folder or an unencrypted backup can read it.
- **Diagnostics keep device and area names.** The API key, titles and email addresses are removed. Read the file before you share it.

Do report an API key that shows up in logs, error messages or a diagnostics download, anything sent to TypeSafe AI that the README says is not sent, or a way to make Gut Check do something listed under [What Gut Check will never do](README.md#what-gut-check-will-never-do). That includes a device name or release note that makes it act without your confirmation.
