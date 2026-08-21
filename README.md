# RelayEngine

A multi-provider payment webhook reliability platform supporting **Paystack** and **Flutterwave**.

RelayEngine ensures that payment webhook notifications are received, validated, deduplicated, and reliably delivered to your application — even when upstream providers experience delivery failures or delays.

## Current Stage

**Project Foundation** — This repository contains the initial Django project structure and configuration. Application logic, webhook endpoints, and integrations will be built incrementally.

## Getting Started

1. Create a virtual environment and activate it:

```bash
python -m venv .venv
source .venv/Scripts/activate  # Windows
```

2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Copy the example environment file and fill in your values:

```bash
cp .env.example .env
```

4. Run the development server:

```bash
python manage.py runserver
```
