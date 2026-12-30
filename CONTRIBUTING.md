# Contributing to ev-journal

Thank you for your interest. This is my own setup, made for one car and one
home ([README](README.md)). You can read it, copy it, ask and send a change,
but there is no support. I may also say no to a good change, because it does
not fit this setup.

For a small fix, open a pull request directly. For something bigger, open an
[issue](https://github.com/groupsky/ev-journal/issues) first, so you do not
build something that does not fit.

## The code is public, the data is not

- Never put real places, place names, coordinates, routes, GPS tracks,
  receipts, prices paid or tokens into code, tests, docs, commits, issues or
  pull requests. Take them out of a log before you paste it.
- Tests use made-up places near 0° N 0° E (open sea). A test in CI fails when
  the repo holds a coordinate more than 1° away from there.

The full list is in [AGENTS.md](AGENTS.md).

## Set up and test

You need `git` and Python 3.12 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

One test needs an InfluxDB 1.x server and is skipped without it. CI starts a
server and runs this test too. To run it yourself, see the `influxdb` service
and the `EVJ_TEST_*` settings in
[.github/workflows/ci.yml](.github/workflows/ci.yml).

## Send a pull request

- One change in each pull request. Keep it small.
- Add or change tests for the code you change, with made-up data.
- Change the docs in the same pull request. The design is in
  [docs/design.md](docs/design.md).
- Use plain, simple English.
- You may use AI tools when you understand the change. You answer for what you
  send: run it, and say in the pull request which tool wrote a big part.

## License

ev-journal is under the [Apache License 2.0](LICENSE). What you send is under
the same license, and there is nothing to sign. The pull request form has
one box about the license: tick it when you wrote the change, or may send it
under this license.
