package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;

import dev.opspilot.orders.contract.ServiceClient.Sample;
import io.opentelemetry.exporter.otlp.http.trace.OtlpHttpSpanExporter;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.context.ApplicationContext;

/**
 * Metric names, labels and buckets that the MCP server's PromQL catalog queries
 * (opspilot_mcp/metrics.py), and the JSON log lines its log search parses
 * (opspilot_mcp/logsearch.py).
 */
class TelemetryContractTest extends ContractTestSupport {

    /** The same buckets as the Python services (opsdemo/common/metrics.py), in seconds. */
    private static final List<String> BUCKETS = List.of("0.005", "0.01", "0.025", "0.05", "0.075", "0.1", "0.15",
            "0.25", "0.4", "0.6", "0.8", "1.0", "1.25", "1.5", "2.0", "2.5", "3.0", "5.0", "10.0", "+Inf");

    @Autowired
    ApplicationContext context;

    @Test
    void exposesRequestMetricsUnderTheNamesAndLabelsThePromqlCatalogUses() {
        int id = orders.post("/orders", ORDER).json("$.id");
        orders.get("/orders/" + id);
        List<Sample> samples = orders.scrape();

        Sample created = only(samples, "http_server_requests_seconds_count",
                Map.of("method", "POST", "uri", "/orders", "status", "201"));
        assertThat(created.labels()).containsOnlyKeys("error", "exception", "method", "outcome", "status", "uri")
                .containsEntry("outcome", "SUCCESS");
        only(samples, "http_server_requests_seconds_count", Map.of("method", "GET", "uri", "/orders/{id}", "status", "200"));
        assertThat(buckets(samples, "http_server_requests_seconds_bucket", Map.of("uri", "/orders", "status", "201")))
                .isEqualTo(BUCKETS);
        assertThat(samples)
                .filteredOn(sample -> sample.name().startsWith("http_server_requests"))
                .noneMatch(sample -> sample.labels().getOrDefault("uri", "").startsWith("/actuator"));

        Sample charged = only(samples, "http_client_requests_seconds_count",
                Map.of("client_name", "127.0.0.1", "method", "POST", "uri", "/charges", "status", "201"));
        assertThat(charged.labels())
                .containsOnlyKeys("client_name", "error", "exception", "method", "outcome", "status", "uri")
                .containsEntry("outcome", "SUCCESS");
        assertThat(buckets(samples, "http_client_requests_seconds_bucket", Map.of("uri", "/charges", "status", "201")))
                .isEqualTo(BUCKETS);

        assertThat(only(samples, "hikaricp_connections_max", Map.of("pool", "orders-db")).value()).isEqualTo(5.0);
        only(samples, "hikaricp_connections_active", Map.of("pool", "orders-db"));
        only(samples, "hikaricp_connections_pending", Map.of("pool", "orders-db"));
        assertThat(samples).anyMatch(sample -> sample.name().equals("jvm_memory_used_bytes")
                && "heap".equals(sample.labels().get("area")));
    }

    @Test
    void labelsFailedUpstreamCallsTheWayUpstreamErrorRateCountsThem() {
        PAYMENTS.failWith(503);
        orders.post("/orders", ORDER);
        orders.put("/admin/config", "{\"values\":{\"payments.base-url\":\"http://127.0.0.1:9\"}}");
        orders.post("/orders", ORDER);
        List<Sample> samples = orders.scrape();

        // upstream_error_rate counts outcome=~"SERVER_ERROR|UNKNOWN", per client_name.
        assertThat(only(samples, "http_client_requests_seconds_count",
                        Map.of("client_name", "127.0.0.1", "uri", "/charges", "status", "503")).labels())
                .containsEntry("outcome", "SERVER_ERROR");
        assertThat(samples).anyMatch(sample -> sample.name().equals("http_client_requests_seconds_count")
                && "UNKNOWN".equals(sample.labels().get("outcome"))
                && "ResourceAccessException".equals(sample.labels().get("exception")));
    }

    @Test
    void writesOneStructuredAccessLogLinePerBusinessRequest(CapturedOutput output) {
        orders.post("/orders", ORDER, "traceparent", TRACEPARENT);
        orders.get("/actuator/health");
        PAYMENTS.failWith(500);
        orders.post("/orders", ORDER);

        Map<String, Object> line = ServiceClient.awaitLogLine(output, ServiceClient.logger("http.access", "POST /orders 201 "));
        assertThat(line).containsOnlyKeys("@timestamp", "@version", "message", "logger_name", "thread_name", "level",
                "level_value", "traceId", "spanId", "http_method", "http_path", "http_status", "duration_ms", "service");
        assertThat((String) line.get("@timestamp")).matches(ISO_TIMESTAMP);
        assertThat((String) line.get("message")).matches("POST /orders 201 \\d+ms");
        assertThat(line).containsEntry("level", "INFO").containsEntry("level_value", 20000)
                .containsEntry("http_method", "POST").containsEntry("http_path", "/orders")
                .containsEntry("http_status", 201).containsEntry("service", "orders")
                .containsEntry("@version", "1").containsEntry("traceId", TRACE_ID);
        assertThat((String) line.get("spanId")).matches("[0-9a-f]{16}");
        assertThat(line.get("duration_ms")).isInstanceOf(Number.class);

        Map<String, Object> failed = ServiceClient.awaitLogLine(output, ServiceClient.logger("http.access", "POST /orders 502 "));
        assertThat(failed).containsEntry("level", "WARN").containsEntry("level_value", 30000);
        assertThat((String) failed.get("traceId")).matches("[0-9a-f]{32}");
        assertThat(ServiceClient.logLines(output))
                .noneMatch(l -> String.valueOf(l.get("http_path")).startsWith("/actuator"));
    }

    @Test
    void exportsNoSpansWhileTracingIsOff() {
        assertThat(context.getBeanNamesForType(OtlpHttpSpanExporter.class)).isEmpty();
        assertThat(TRACES.exports()).isEmpty();
    }

    private static Sample only(List<Sample> samples, String name, Map<String, String> labels) {
        List<Sample> matching = samples.stream()
                .filter(sample -> sample.name().equals(name))
                .filter(sample -> labels.entrySet().stream()
                        .allMatch(e -> Objects.equals(sample.labels().get(e.getKey()), e.getValue())))
                .toList();
        assertThat(matching).as(name + " " + labels).hasSize(1);
        return matching.get(0);
    }

    private static List<String> buckets(List<Sample> samples, String name, Map<String, String> labels) {
        return samples.stream()
                .filter(sample -> sample.name().equals(name))
                .filter(sample -> labels.entrySet().stream()
                        .allMatch(e -> Objects.equals(sample.labels().get(e.getKey()), e.getValue())))
                .map(sample -> sample.labels().get("le"))
                .toList();
    }
}
