package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.HexFormat;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.autoconfigure.actuate.observability.AutoConfigureObservability;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;

/**
 * With OPSPILOT_TRACING_ENABLED=true (what docker compose and the Kubernetes manifest set to turn
 * tracing on) spans go to OTEL_EXPORTER_OTLP_ENDPOINT over OTLP/HTTP, inside the caller's trace.
 */
@SpringBootTest(
        webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT,
        properties = {
            "OPSPILOT_TRACING_ENABLED=true",
            "spring.datasource.url=jdbc:h2:mem:orders-traces" + ContractTestSupport.H2_POSTGRES_MODE,
            "spring.datasource.username=sa",
            "spring.datasource.password="
        })
@AutoConfigureObservability
class TraceExportContractTest {

    static final OtlpStub JAEGER = OtlpStub.start();

    @DynamicPropertySource
    static void neighbours(DynamicPropertyRegistry registry) {
        registry.add("PAYMENTS_URL", ContractTestSupport.PAYMENTS::baseUrl);
        registry.add("OTEL_EXPORTER_OTLP_ENDPOINT", JAEGER::baseUrl);
    }

    @LocalServerPort
    int port;

    @Test
    void exportsTheRequestSpansOverOtlpHttp() {
        ServiceClient orders = new ServiceClient(port);

        assertThat(orders.post("/orders", ContractTestSupport.ORDER, "traceparent", ContractTestSupport.TRACEPARENT)
                        .status())
                .isEqualTo(201);

        byte[] traceId = HexFormat.of().parseHex(ContractTestSupport.TRACE_ID);
        await().atMost(Duration.ofSeconds(20)).until(() -> JAEGER.exports().stream()
                .anyMatch(export -> contains(export.body(), traceId)));
        OtlpStub.Export export = JAEGER.exports().stream()
                .filter(e -> contains(e.body(), traceId))
                .findFirst()
                .orElseThrow();
        assertThat(export.path()).isEqualTo("/v1/traces");
        assertThat(export.contentType()).isEqualTo("application/x-protobuf");
        String strings = new String(export.body(), StandardCharsets.ISO_8859_1);
        assertThat(strings).contains("http post /orders").contains("orders");
    }

    private static boolean contains(byte[] haystack, byte[] needle) {
        outer:
        for (int i = 0; i <= haystack.length - needle.length; i++) {
            for (int j = 0; j < needle.length; j++) {
                if (haystack[i + j] != needle[j]) {
                    continue outer;
                }
            }
            return true;
        }
        return false;
    }
}
