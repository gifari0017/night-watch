# Night Watch

Night Watch is a FastAPI service for the RUET Night Watch qualifier. It processes
simulated banking events in sequence and applies the active fraud rules to
decide whether to approve, hold, or decline outgoing payments.

## Setup

Use Python 3.11 or newer. Install the app and test dependencies in a virtual environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
```

## Run

```sh
python3 -m app.main
```

The default address is `http://127.0.0.1:8000`. Set `HOST` and `PORT` to override it.
Run one worker and one instance because session state is held in memory.

## Test

```sh
python3 -m unittest discover -s tests -v
```

With the app running, replay the official practice night and variants.

```sh
python3 replay_night0.py http://127.0.0.1:8000 Night_Watch_Night_0.json --variants
```

## Credits

The supplied QueueStorm project served as the architecture reference.

Development tool: OpenAI Codex.
