package dev.opspilot.orders.contract;

import static dev.opspilot.orders.contract.ServiceClient.awaitLogLine;
import static dev.opspilot.orders.contract.ServiceClient.logLines;
import static dev.opspilot.orders.contract.ServiceClient.logger;
import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import dev.opspilot.orders.contract.ServiceClient.Reply;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.system.CapturedOutput;

/**
 * What each injected fault looks like from outside: the answers, the health check, the metrics
 * and the log lines. The simulated backend (opspilot_mcp/backends/simulated.py) quotes several of
 * these log lines and stack frames, so they have to stay as they are.
 */
class FaultModesContractTest extends ContractTestSupport {

    /** The logstash members plus the fields the service adds; logsearch.py reads them by name. */
    private static final List<String> LOG_MEMBERS = List.of("@timestamp", "@version", "message", "logger_name",
            "thread_name", "level", "level_value", "traceId", "spanId", "service", "stack_trace", "error_type",
            "http_method", "http_path", "http_status", "duration_ms", "upstream");

    @Test
    void outageAnswers503ToEverythingButTheAdminApiAndLeavesNoTelemetry(CapturedOutput output) {
        double requestsBefore = requestsCounted();
        orders.put("/admin/failures", "{\"outage\":true}");

        for (Reply reply : List.of(orders.get("/orders/1"), orders.post("/orders", ORDER),
                orders.get("/actuator/health"), orders.get("/actuator/prometheus"))) {
            assertThat(reply.status()).isEqualTo(503);
            assertThat(reply.contentType()).isEqualTo("application/json;charset=ISO-8859-1");
            assertThat(reply.body()).isEqualTo("{\"error\":\"service_unavailable\"}");
        }
        assertThat(orders.get("/admin/failures").<Boolean>json("$.outage")).isTrue();

        orders.delete("/admin/failures");
        assertThat(requestsCounted()).isEqualTo(requestsBefore);
        assertThat(logLines(output)).noneMatch(line -> "http.access".equals(line.get("logger_name")));
    }

    @Test
    void latencySpikeSlowsBusinessRequestsInsideTheMeasurement(CapturedOutput output) {
        orders.put("/admin/failures", "{\"latency_ms\":300,\"latency_jitter_ms\":0}");

        long started = System.nanoTime();
        assertThat(orders.get("/orders/424242").status()).isEqualTo(404);
        assertThat((System.nanoTime() - started) / 1_000_000).isGreaterThanOrEqualTo(300);

        Map<String, Object> line = awaitLogLine(output, logger("http.access", "GET /orders/424242 404 "));
        assertThat(((Number) line.get("duration_ms")).doubleValue()).isGreaterThanOrEqualTo(300.0);
    }

    @Test
    void errorSpikeFailsOrdersWithAGenuineNullPointerException(CapturedOutput output) {
        orders.put("/admin/failures", "{\"error_rate\":1.0}");

        Reply failed = orders.post("/orders", ORDER);

        assertThat(failed.status()).isEqualTo(500);
        assertThat(OrdersApiContractTest.errorBody(failed))
                .isEqualTo(Map.of("error", "internal_error", "detail", "unexpected error"));
        Map<String, Object> line =
                awaitLogLine(output, logger("http.server", "Unhandled exception while handling POST /orders"));
        assertThat(line).containsEntry("level", "ERROR").containsEntry("error_type", "NullPointerException")
                .containsEntry("http_method", "POST").containsEntry("http_path", "/orders");
        assertThat((String) line.get("traceId")).matches("[0-9a-f]{32}");
        // simulated.py's _JAVA_NPE quotes this message and these frames.
        assertThat((String) line.get("stack_trace"))
                .startsWith("java.lang.NullPointerException: Cannot invoke \"java.math.BigDecimal.negate()\" because"
                        + " \"discount\" is null\n"
                        + "\tat dev.opspilot.orders.domain.OrderPricing.totalCents(OrderPricing.java:27)\n")
                .contains("\tat dev.opspilot.orders.domain.OrderService.create(OrderService.java:25)\n")
                .contains("\tat dev.opspilot.orders.api.OrderController.create(OrderController.java:27)\n");
        assertThat(awaitLogLine(output, logger("http.access", "POST /orders 500 "))).containsEntry("level", "WARN");
    }

    @Test
    void failedChargesAreLoggedOnBothSidesAndAnswered502(CapturedOutput output) {
        PAYMENTS.failWith(500);

        Reply failed = orders.post("/orders", ORDER);

        assertThat(failed.status()).isEqualTo(502);
        assertThat(OrdersApiContractTest.errorBody(failed))
                .isEqualTo(Map.of("error", "payment_failed", "detail", "payments returned HTTP 500"));
        assertThat(awaitLogLine(output, logger("upstream.payments", "Call to payments returned HTTP 500: POST /charges")))
                .containsEntry("level", "ERROR").containsEntry("upstream", "payments").containsEntry("http_status", 500);
        assertThat(awaitLogLine(output, logger("http.server", "Order could not be completed: payments returned HTTP 500")))
                .containsEntry("level", "WARN").containsEntry("http_method", "POST").containsEntry("http_path", "/orders");
    }

    @Test
    void badPaymentsUrlsAreLoggedWithTheCause(CapturedOutput output) {
        // bad_config_deploy points orders at a payments host that does not resolve.
        orders.put("/admin/config", "{\"version\":\"1.8.4\",\"values\":{\"payments.base-url\":\"http://payments-v2.invalid:8080\"}}");

        Reply failed = orders.post("/orders", ORDER);

        assertThat(failed.status()).isEqualTo(502);
        assertThat(OrdersApiContractTest.errorBody(failed))
                .isEqualTo(Map.of("error", "payment_failed", "detail", "payments call failed"));
        Map<String, Object> unresolved = awaitLogLine(output, logger("upstream.payments", "Call to payments failed: "));
        assertThat(unresolved).containsEntry("level", "ERROR").containsEntry("upstream", "payments")
                .containsEntry("error_type", "UnknownHostException");
        // The resolver may add its own reason after the host name, depending on the platform.
        assertThat((String) unresolved.get("message")).matches("Call to payments failed: UnknownHostException: "
                + "payments-v2\\.invalid(: .+)? \\(POST http://payments-v2\\.invalid:8080/charges\\)");
        assertThat(awaitLogLine(output, logger("http.server", "Order could not be completed: payments call failed")))
                .containsEntry("level", "WARN");

        orders.put("/admin/config", "{\"values\":{\"payments.base-url\":\"http://127.0.0.1:9\"}}");
        assertThat(orders.post("/orders", ORDER).status()).isEqualTo(502);
        assertThat(awaitLogLine(output, logger("upstream.payments", "Call to payments failed: ConnectException: ")))
                .containsEntry("error_type", "ConnectException")
                .containsEntry("message", "Call to payments failed: ConnectException: Connection refused"
                        + " (POST http://127.0.0.1:9/charges)");
    }

    @Test
    void slowChargesAreFlagged(CapturedOutput output) {
        PAYMENTS.delay(1100);

        assertThat(orders.post("/orders", ORDER).status()).isEqualTo(201);

        Map<String, Object> line = awaitLogLine(output, logger("upstream.payments", "Slow call to payments: "));
        assertThat((String) line.get("message")).matches("Slow call to payments: POST /charges took \\d+ ms");
        assertThat(line).containsEntry("level", "WARN").containsEntry("upstream", "payments");
        assertThat(((Number) line.get("duration_ms")).longValue()).isGreaterThanOrEqualTo(1100);
    }

    @Test
    void poolExhaustionDrainsThePoolFailsTheHealthCheckAndIsReportedAsALeak(CapturedOutput output) {
        orders.put("/admin/failures", "{\"pool_exhaustion\":true}");
        awaitLogLine(output, logger("dev.opspilot.orders.export.OrderExportJob", "Order export started"));
        await().atMost(Duration.ofSeconds(10)).until(() -> poolGauge("hikaricp_connections_active") == 5.0);

        Reply failed = orders.post("/orders", ORDER);

        assertThat(failed.status()).isEqualTo(503);
        assertThat(OrdersApiContractTest.errorBody(failed))
                .isEqualTo(Map.of("error", "database_unavailable", "detail", "database access failed"));
        Map<String, Object> error = awaitLogLine(output, logger("http.server", "Database access failed on POST /orders: "));
        assertThat(error).containsEntry("level", "ERROR").containsEntry("error_type", "SQLTransientConnectionException");
        assertThat((String) error.get("message")).matches("Database access failed on POST /orders: orders-db - "
                + "Connection is not available, request timed out after \\d+ms \\(total=5, active=5, idle=0, waiting=\\d+\\)");

        Reply health = orders.get("/actuator/health");
        assertThat(health.status()).isEqualTo(503);
        assertThat(health.<String>json("$.status")).isEqualTo("DOWN");
        assertThat(health.<String>json("$.components.db.status")).isEqualTo("DOWN");
        assertThat(health.<String>json("$.components.db.details.error"))
                .isEqualTo("org.springframework.jdbc.CannotGetJdbcConnectionException: Failed to obtain JDBC Connection");
        assertThat(health.<String>json("$.components.service.status")).isEqualTo("UP");

        assertThat((String) awaitLogLine(output, logger("dev.opspilot.orders.export.OrderExportJob",
                        "Order export batch failed: ")).get("message"))
                .matches("Order export batch failed: orders-db - Connection is not available, request timed out after"
                        + " \\d+ms \\(total=5, active=5, idle=0, waiting=\\d+\\)");
        // Hikari's leak detection (10 s threshold) names the export job, as simulated.py's _JAVA_LEAK does.
        Map<String, Object> leak = awaitLogLine(output, logger("com.zaxxer.hikari.pool.ProxyLeakTask", "Connection leak"));
        assertThat(leak).containsEntry("level", "WARN");
        assertThat((String) leak.get("message"))
                .matches("Connection leak detection triggered for .+ on thread order-export-worker, stack trace follows");
        assertThat((String) leak.get("stack_trace"))
                .startsWith("java.lang.Exception: Apparent connection leak detected\n"
                        + "\tat com.zaxxer.hikari.HikariDataSource.getConnection(HikariDataSource.java:")
                .contains("\tat dev.opspilot.orders.export.OrderExportJob.readBatch(OrderExportJob.java:81)\n");

        orders.delete("/admin/failures");
        awaitLogLine(output, logger("dev.opspilot.orders.export.OrderExportJob", "Order export stopped"));
        await().atMost(Duration.ofSeconds(10)).until(() -> orders.get("/actuator/health").status() == 200);
        assertThat(orders.post("/orders", ORDER).status()).isEqualTo(201);

        // Every line, the framework's and Hikari's included, has only these members.
        assertThat(logLines(output))
                .anyMatch(line -> String.valueOf(line.get("logger_name")).endsWith(".DataSourceHealthIndicator"))
                .allSatisfy(line -> assertThat(line.keySet()).isSubsetOf(LOG_MEMBERS));
    }

    /** Business requests counted in http_server_requests_seconds, across every series. */
    private double requestsCounted() {
        return orders.scrape().stream()
                .filter(sample -> sample.name().equals("http_server_requests_seconds_count"))
                .mapToDouble(ServiceClient.Sample::value)
                .sum();
    }

    private double poolGauge(String name) {
        return orders.scrape().stream()
                .filter(sample -> sample.name().equals(name) && "orders-db".equals(sample.labels().get("pool")))
                .findFirst()
                .orElseThrow()
                .value();
    }
}
