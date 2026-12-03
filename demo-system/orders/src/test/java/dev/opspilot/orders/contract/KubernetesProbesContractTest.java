package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;

import dev.opspilot.orders.contract.ServiceClient.Reply;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;

/**
 * On Kubernetes the readiness group answers, because deploy/kubernetes/orders.yaml uses
 * /actuator/health/readiness as the startup probe. Its own context: the platform is fixed at
 * startup.
 */
@SpringBootTest(
        webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT,
        properties = {
            "spring.main.cloud-platform=kubernetes",
            "spring.datasource.url=jdbc:h2:mem:orders-k8s" + ContractTestSupport.H2_POSTGRES_MODE,
            "spring.datasource.username=sa",
            "spring.datasource.password="
        })
class KubernetesProbesContractTest {

    @LocalServerPort
    int port;

    @Test
    void answersTheStartupProbeAndAddsTheAvailabilityStates() {
        ServiceClient orders = new ServiceClient(port);

        Reply readiness = orders.get("/actuator/health/readiness");
        assertThat(readiness.status()).isEqualTo(200);
        assertThat(readiness.<String>json("$.status")).isEqualTo("UP");
        assertThat(orders.get("/actuator/health/liveness").status()).isEqualTo(200);
        assertThat(orders.get("/actuator/health").<Map<String, Object>>json("$.components"))
                .containsOnlyKeys("db", "livenessState", "ping", "readinessState", "service");
    }
}
