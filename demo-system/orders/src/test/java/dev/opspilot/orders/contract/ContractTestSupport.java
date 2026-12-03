package dev.opspilot.orders.contract;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;

/**
 * The whole service on a random port, with production logging, metrics and tracing, against an
 * in-memory database (H2 in PostgreSQL mode) and a stub payments service. The tests talk to it
 * over HTTP like its real clients and pin what they rely on: the HTTP and admin APIs, health,
 * metric names and labels, log lines and the failure modes. All subclasses share one context.
 *
 * <p>Spring Boot's test support turns metrics export and tracing off only when its
 * spring-boot-micrometer-*-test modules are on the classpath; this module does not use them.
 */
@SpringBootTest(
        webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT,
        properties = {
            "spring.datasource.url=jdbc:h2:mem:orders" + ContractTestSupport.H2_POSTGRES_MODE,
            "spring.datasource.username=sa",
            "spring.datasource.password="
        })
@ExtendWith(OutputCaptureExtension.class)
abstract class ContractTestSupport {

    /** H2 close enough to Postgres for schema.sql, which it runs unchanged (H2 lacks timestamptz). */
    static final String H2_POSTGRES_MODE = ";MODE=PostgreSQL;DATABASE_TO_LOWER=TRUE;DB_CLOSE_DELAY=-1"
            + ";INIT=CREATE DOMAIN IF NOT EXISTS TIMESTAMPTZ AS TIMESTAMP WITH TIME ZONE";

    static final String ORDER = """
            {"customer_id":"cust-42","currency":"USD","items":[\
            {"sku":"SKU-1001","quantity":2,"unit_price_cents":12999},\
            {"sku":"SKU-1003","quantity":1,"unit_price_cents":2899}]}""";
    static final String TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736";
    static final String TRACEPARENT = "00-" + TRACE_ID + "-00f067aa0ba902b7-01";
    static final String ISO_TIMESTAMP = "\\d{4}-\\d\\d-\\d\\dT\\d\\d:\\d\\d:\\d\\d(\\.\\d+)?(Z|[+-]\\d\\d:\\d\\d)";

    static final PaymentsStub PAYMENTS = PaymentsStub.start();
    /** Where traces would go; tracing export is off unless OPSPILOT_TRACING_ENABLED is set. */
    static final OtlpStub TRACES = OtlpStub.start();

    @DynamicPropertySource
    static void neighbours(DynamicPropertyRegistry registry) {
        // The environment variables docker compose sets for orders.
        registry.add("PAYMENTS_URL", PAYMENTS::baseUrl);
        registry.add("OTEL_EXPORTER_OTLP_ENDPOINT", TRACES::baseUrl);
    }

    @LocalServerPort
    int port;

    ServiceClient orders;

    @BeforeEach
    void connect() {
        orders = new ServiceClient(port);
    }

    /** What the control plane's reset does: clear every failure mode, restore the baseline. */
    @AfterEach
    void resetService() {
        orders.delete("/admin/failures");
        orders.put("/admin/config", """
                {"version":"1.8.3","values":{"payments.base-url":"%s","payments.timeout-ms":2000}}"""
                .formatted(PAYMENTS.baseUrl()));
        PAYMENTS.reset();
    }
}
