package dev.opspilot.orders.contract;

import static org.assertj.core.api.Assertions.assertThat;

import com.jayway.jsonpath.JsonPath;
import dev.opspilot.orders.contract.ServiceClient.Reply;
import java.util.List;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.junit.jupiter.api.Test;

/** The orders API as storefront uses it (opsdemo/storefront/app.py), byte for byte where it can be. */
class OrdersApiContractTest extends ContractTestSupport {

    /** snake_case, in declaration order, compact, nulls left out. */
    private static final Pattern PAID_ORDER = Pattern.compile("\\{\"id\":(\\d+),\"customer_id\":\"cust-42\","
            + "\"status\":\"PAID\",\"currency\":\"USD\",\"total_cents\":28897,\"charge_id\":\"ch_[0-9a-f]{16}\","
            + "\"items\":\\[\\{\"sku\":\"SKU-1001\",\"quantity\":2,\"unit_price_cents\":12999},"
            + "\\{\"sku\":\"SKU-1003\",\"quantity\":1,\"unit_price_cents\":2899}],"
            + "\"created_at\":\"" + ISO_TIMESTAMP + "\"}");

    @Test
    void createsAnOrderAndReadsItBack() {
        Reply created = orders.post("/orders", ORDER);

        assertThat(created.status()).isEqualTo(201);
        assertThat(created.contentType()).isEqualTo("application/json");
        Matcher order = PAID_ORDER.matcher(created.body());
        assertThat(order.matches()).as(created.body()).isTrue();

        Reply read = orders.get("/orders/" + order.group(1));
        assertThat(read.status()).isEqualTo(200);
        assertThat(read.contentType()).isEqualTo("application/json");
        assertThat(read.body()).isEqualTo(created.body());
    }

    @Test
    void chargesPaymentsInSnakeCaseAndPassesTheTraceContextOn() {
        orders.post("/orders", ORDER, "traceparent", TRACEPARENT);

        PaymentsStub.Received charge = PAYMENTS.received().get(0);
        assertThat(charge.body()).matches("\\{\"order_id\":\\d+,\"amount_cents\":28897,\"currency\":\"USD\"}");
        assertThat(charge.header("Content-Type")).isEqualTo("application/json");
        assertThat(charge.header("traceparent")).matches("00-" + TRACE_ID + "-[0-9a-f]{16}-01");
    }

    @Test
    void leavesTheChargeIdOutOfAnOrderWhosePaymentFailed() {
        PAYMENTS.failWith(500);
        assertThat(orders.post("/orders", ORDER).status()).isEqualTo(502);
        int id = JsonPath.read(PAYMENTS.received().get(0).body(), "$.order_id");

        Reply read = orders.get("/orders/" + id);

        assertThat(read.status()).isEqualTo(200);
        assertThat(read.<String>json("$.status")).isEqualTo("PAYMENT_FAILED");
        assertThat(read.body()).doesNotContain("charge_id");
    }

    @Test
    void ignoresUnknownFieldsAndDefaultsTheCurrency() {
        Reply created = orders.post("/orders", """
                {"customer_id":"cust-7","note":"gift","items":[\
                {"sku":"SKU-2001","quantity":1,"unit_price_cents":500,"color":"red"}]}""");

        assertThat(created.status()).isEqualTo(201);
        assertThat(created.<String>json("$.currency")).isEqualTo("USD");
        assertThat(created.<Integer>json("$.total_cents")).isEqualTo(500);
    }

    @Test
    void answersAnUnknownOrderWith404() {
        Reply missing = orders.get("/orders/424242");

        assertThat(missing.status()).isEqualTo(404);
        assertThat(missing.contentType()).isEqualTo("application/json");
        assertThat(errorBody(missing)).isEqualTo(Map.of("error", "not_found", "detail", "order 424242 not found"));
    }

    @Test
    void answersAnInvalidOrderWith400AndTheBindingResult() {
        Reply invalid = orders.post("/orders", "{\"currency\":\"usd\",\"items\":[]}");

        assertThat(invalid.status()).isEqualTo(400);
        assertThat(invalid.<String>json("$.error")).isEqualTo("invalid_request");
        assertThat(invalid.<String>json("$.detail"))
                .startsWith("org.springframework.validation.BeanPropertyBindingResult: 3 errors\n")
                .contains("Field error in object 'createOrderRequest' on field 'customerId': rejected value [null];")
                .contains("default message [must not be blank]")
                .contains("default message [must match \"[A-Z]{3}\"]")
                .contains("default message [must not be empty]");
    }

    @Test
    void answersEveryOtherFailureWithTheGenericErrorBody() {
        List<Reply> replies = List.of(
                orders.post("/orders", "{not json"),
                orders.send("POST", "/orders", "customer_id=c", "Content-Type", "application/x-www-form-urlencoded"),
                orders.get("/orders/abc"),
                orders.delete("/orders/1"),
                orders.get("/nope"));

        for (Reply reply : replies) {
            assertThat(reply.status()).as(reply.body()).isEqualTo(500);
            assertThat(reply.contentType()).isEqualTo("application/json");
            assertThat(errorBody(reply)).isEqualTo(Map.of("error", "internal_error", "detail", "unexpected error"));
        }
    }

    /** Error bodies are maps: compare them as such, their key order is not stable. */
    static Map<String, Object> errorBody(Reply reply) {
        return reply.json("$");
    }
}
