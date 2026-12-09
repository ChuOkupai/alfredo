# Contributing to Alfredo

Thanks for your interest in Alfredo!

## License of contributions

Alfredo is licensed under the [Apache License 2.0](LICENSE). Contributions are accepted under the same license (inbound = outbound).

## Developer Certificate of Origin

Every commit must be signed off, certifying the [Developer Certificate of Origin 1.1](https://developercertificate.org):

```sh
git commit -s
```

This adds a `Signed-off-by: Your Name <you@example.com>` line to the commit message.

## Privacy rule

Never commit real personal data: use fictitious data only (Alice, Bob, Acme Corp, ExampleCo, Springfield). Run the privacy guard before opening a pull request:

```sh
uv run scripts/check_pii.py
```

## Development

```sh
uv sync --extra dev
uv run --extra dev pytest -q
```
