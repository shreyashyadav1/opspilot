package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;

import dev.opspilot.orders.contract.ServiceClient.Reply;
import java.util.Map;
import org.junit.jupiter.api.Test;

/**
 * /actuator/health as the MCP server reads it (opspilot_mcp/backends/live.py): the HTTP status,
 * the component statuses, and the deployed version under components.service.details.
 */
class HealthContractTest extends ContractTestSupport {

    @Test
    void reportsTheDatabaseAndTheDeployedVersion() {
        Reply health = orders.get("/actuator/health");

        assertThat(health.status()).isEqualTo(200);
        assertThat(health.contentType()).isEqualTo("application/vnd.spring-boot.actuator.v3+json");
        assertThat(health.<String>json("$.status")).isEqualTo("UP");
        // Not on Kubernetes, so no liveness or readiness state (see KubernetesProbesContractTest).
        assertThat(health.<Map<String, Object>>json("$.components")).containsOnlyKeys("db", "ping", "service");
        assertThat(health.<String>json("$.components.db.status")).isEqualTo("UP");
        assertThat(health.<Map<String, Object>>json("$.components.service"))
                .isEqualTo(Map.of("status", "UP", "details", Map.of("name", "orders", "version", "1.8.3")));
    }

    @Test
    void exposesOnlyHealthAndPrometheus() {
        assertThat(orders.get("/actuator").<Map<String, Object>>json("$._links"))
                .containsOnlyKeys("self", "health", "health-path", "prometheus");
        assertThat(orders.get("/actuator/health/readiness").status()).isEqualTo(404);
        assertThat(orders.get("/actuator/health/liveness").status()).isEqualTo(404);
    }
}
