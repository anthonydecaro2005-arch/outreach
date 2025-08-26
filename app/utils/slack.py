import os, requests, socket, traceback

def _host():
    try: return socket.gethostname()
    except: return "unknown-host"

def report_critical_error_to_slack(error_type: str, error_details: str):
    """
    Critical-only alert (scraper side). Keep Slack quiet unless action is needed.
    """
    webhook = os.getenv("SLACK_SCRAPE_ERROR_WEBHOOK_URL", "").strip()
    if not webhook:
        return  # fail quiet if not configured

    # Trim huge traces
    error_details = (error_details or "")[:3000]

    text = (
        ":rotating_light: *CRITICAL SCRAPER FAILURE* :rotating_light:\n"
        f"*Host:* `{_host()}`\n"
        f"*Type:* `{(error_type or 'Unknown')}`\n"
        f"*Details:*\n```{error_details}```"
    )
    try:
        requests.post(webhook, json={"text": text}, timeout=5)
    except Exception as e:
        print(f"SLACK POST FAILED: {e}", flush=True)
