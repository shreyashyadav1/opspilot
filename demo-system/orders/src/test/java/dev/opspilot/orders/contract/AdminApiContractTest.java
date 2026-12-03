package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;

import dev.opspilot.orders.contract.ServiceClient.Reply;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.system.CapturedOutput;

/** The internal admin API as the control plane drives it (opsdemo/control_plane/chaos.py). */
class AdminApiContractTest extends ContractTestSupport {

    private static final String NO_FAILURES =
            "{\"latency_ms\":0,\"latency_jitter_ms\":0,\"error_rate\":0.0,\"outage\":false,\"pool_exhaustion\":false}";

    @Test
    void reportsNoFailureModesByDefault() {
        Reply modes = orders.get("/admin/failures");

        assertThat(modes.status()).isEqualTo(200);
        assertThat(modes.contentType()).isEqualTo("application/json");
        assertThat(modes.body()).isEqualTo(NO_FAILURES);
    }

    @Test
    void takesPartialBodiesTheWayTheChaosApiSendsThem() {
        // The chaos API sends only the fields of the fault it injects, and {} once it is cleared.
        assertThat(orders.put("/admin/failures", "{\"latency_ms\":1200,\"latency_jitter_ms\":150}").body())
                .isEqualTo("{\"latency_ms\":1200,\"latency_jitter_ms\":150,\"error_rate\":0.0,\"outage\":false,"
                        + "\"pool_exhaustion\":false}");
        assertThat(orders.get("/admin/failures").body()).contains("\"latency_ms\":1200");
        assertThat(orders.put("/admin/failures", "{\"error_rate\":0.4}").body())
                .isEqualTo("{\"latency_ms\":0,\"latency_jitter_ms\":0,\"error_rate\":0.4,\"outage\":false,"
                        + "\"pool_exhaustion\":false}");
        assertThat(orders.put("/admin/failures", "{\"outage\":true}").body()).contains("\"outage\":true");
        assertThat(orders.put("/admin/failures", "{}").body()).isEqualTo(NO_FAILURES);

        orders.put("/admin/failures", "{\"error_rate\":0.4}");
        Reply cleared = orders.delete("/admin/failures");
        assertThat(cleared.status()).isEqualTo(200);
        assertThat(cleared.body()).isEqualTo(NO_FAILURES);
    }

    @Test
    void ignoresFieldsThatOnlyThePythonServicesHave() {
        Reply modes = orders.put(
                "/admin/failures", "{\"error_rate\":0.25,\"memory_leak_kb_per_request\":256,\"memory_leak_limit_mb\":64}");

        assertThat(modes.status()).isEqualTo(200);
        assertThat(modes.<Double>json("$.error_rate")).isEqualTo(0.25);
    }

    @Test
    void rejectsOutOfRangeFailureModesWithoutApplyingThem() {
        for (String body : List.of(
                "{\"latency_ms\":-1}", "{\"latency_ms\":30001}", "{\"latency_jitter_ms\":10001}", "{\"error_rate\":1.5}")) {
            Reply rejected = orders.put("/admin/failures", body);
            assertThat(rejected.status()).as(body).isEqualTo(400);
            assertThat(rejected.<String>json("$.error")).isEqualTo("invalid_request");
            assertThat(rejected.<String>json("$.detail"))
                    .startsWith("org.springframework.validation.BeanPropertyBindingResult: 1 errors\n"
                            + "Field error in object 'failureModes' on field '");
        }
        assertThat(orders.get("/admin/failures").body()).isEqualTo(NO_FAILURES);
    }

    @Test
    void reportsAndAppliesDeployedConfig() {
        Reply config = orders.get("/admin/config");
        assertThat(config.status()).isEqualTo(200);
        assertThat(config.<String>json("$.version")).isEqualTo("1.8.3");
        assertThat(config.body()).contains("\"values\":{\"payments.base-url\":\"" + PAYMENTS.baseUrl()
                + "\",\"payments.timeout-ms\":2000}");

        Reply deployed = orders.put("/admin/config", "{\"version\":\"1.8.4\",\"values\":{\"payments.timeout-ms\":3000}}");

        assertThat(deployed.status()).isEqualTo(200);
        assertThat(deployed.<String>json("$.version")).isEqualTo("1.8.4");
        assertThat(deployed.<Map<String, Object>>json("$.values"))
                .isEqualTo(Map.of("payments.base-url", PAYMENTS.baseUrl(), "payments.timeout-ms", 3000));
        assertThat(orders.get("/actuator/health").<String>json("$.components.service.details.version"))
                .isEqualTo("1.8.4");
    }

    @Test
    void refusesBadConfigWithoutApplyingAnyOfIt() {
        assertRefused("{\"version\":\"9.9.9\",\"values\":{\"feature.x\":true}}", "unknown config key: feature.x");
        assertRefused("{\"values\":{\"payments.timeout-ms\":\"fast\"}}", "payments.timeout-ms must be of type Integer");
        assertRefused("{\"values\":{\"payments.timeout-ms\":0}}", "payments.timeout-ms must be positive");

        Reply config = orders.get("/admin/config");
        assertThat(config.<String>json("$.version")).isEqualTo("1.8.3");
        assertThat(config.<Integer>json("$.values['payments.timeout-ms']")).isEqualTo(2000);
    }

    @Test
    void keepsAdminTrafficOutOfLogsAndMetrics(CapturedOutput output) {
        orders.get("/admin/failures");
        orders.put("/admin/failures", "{\"error_rate\":0.1}");
        orders.get("/admin/config");
        orders.get("/orders/424242");

        ServiceClient.awaitLogLine(output, ServiceClient.logger("http.access", "GET /orders/424242 404"));
        assertThat(ServiceClient.logLines(output))
                .noneMatch(line -> String.valueOf(line.get("http_path")).startsWith("/admin"))
                .noneMatch(line -> String.valueOf(line.get("message")).contains("/admin"));
        assertThat(orders.scrape())
                .filteredOn(sample -> sample.name().startsWith("http_server_requests"))
                .isNotEmpty()
                .noneMatch(sample -> sample.labels().getOrDefault("uri", "").startsWith("/admin"));
    }

    private void assertRefused(String body, String detail) {
        Reply refused = orders.put("/admin/config", body);
        assertThat(refused.status()).as(body).isEqualTo(422);
        assertThat(refused.contentType()).isEqualTo("application/json");
        assertThat(OrdersApiContractTest.errorBody(refused)).isEqualTo(Map.of("error", "request_failed", "detail", detail));
    }
}
