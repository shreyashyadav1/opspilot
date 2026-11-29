from opspilot_agent.prompts import alert_message, served_postgres_metrics, system_prompt


def test_alert_message_names_the_service_and_firing_time():
    text = alert_message(
        "Checkout error rate above SLO", "storefront", "5xx above 2%", started_minutes_ago=3.4
    )
    assert text.splitlines() == [
        "ALERT: Checkout error rate above SLO",
        "Service: storefront",
        "Details: 5xx above 2%",
        "Firing for about 3 minutes.",
        "Investigate the root cause and submit a diagnosis.",
    ]


def test_alert_message_without_a_service_or_details():
    text = alert_message("Checkout latency above SLO", None)
    assert "Service:" not in text
    assert "Details: Checkout latency above SLO" in text


def _query_metric(services: list[str], metrics: list[str]) -> dict:
    """query_metric as the model is offered it (OpenAI tool format)."""
    properties = {"service": {"enum": services}, "metric": {"enum": metrics}}
    function = {"name": "query_metric", "parameters": {"properties": properties}}
    return {"type": "function", "function": function}


def test_the_prompt_lists_only_the_postgres_metrics_the_tools_offer():
    simulated = _query_metric(
        ["storefront", "orders", "payments", "postgres"],
        ["error_rate", "pg_connections", "pg_lock_waits", "pg_longest_transaction_s", "up"],
    )
    live = _query_metric(["storefront", "orders", "payments"], ["error_rate", "up"])
    offered = served_postgres_metrics([simulated])
    assert offered == ("pg_connections", "pg_lock_waits", "pg_longest_transaction_s", "up")
    assert served_postgres_metrics([live]) == ()
    assert served_postgres_metrics([]) == ()

    assert "For postgres: pg_connections, pg_lock_waits" in system_prompt(12, offered)
    without = system_prompt(12, ())
    assert "pg_lock_waits" not in without
    assert "No metrics are collected for postgres here" in without
