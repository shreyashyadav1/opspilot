package dev.opspilot.orders.payments;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.sun.net.httpserver.HttpServer;
import dev.opspilot.orders.runtime.RuntimeSettings;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.web.client.RestClient;

/** Every way a charge can fail must end as a {@link PaymentException}, which the API answers with 502. */
class PaymentsClientTest {

    private static final int TIMEOUT_MS = 200;

    private HttpServer server;
    private final CountDownLatch release = new CountDownLatch(1);
    private volatile int status = 201;
    private volatile long delayMs = 0;
    private volatile String body = "{\"chargeId\":\"ch_1\",\"status\":\"succeeded\"}";

    @BeforeEach
    void startServer() throws IOException {
        server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/charges", exchange -> {
            try {
                if (delayMs > 0) {
                    release.await(delayMs, TimeUnit.MILLISECONDS);
                }
                byte[] reply = body.getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().add("Content-Type", "application/json");
                exchange.sendResponseHeaders(status, reply.length);
                exchange.getResponseBody().write(reply);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            } catch (IOException ignored) {
                // The client gave up and closed the connection.
            } finally {
                exchange.close();
            }
        });
        server.start();
    }

    @AfterEach
    void stopServer() {
        release.countDown();
        server.stop(0);
    }

    private PaymentsClient client(String baseUrl) {
        return new PaymentsClient(RestClient.builder(), new RuntimeSettings("1.8.3", baseUrl, TIMEOUT_MS));
    }

    private String baseUrl() {
        return "http://127.0.0.1:" + server.getAddress().getPort();
    }

    @Test
    void returnsTheCharge() {
        PaymentsClient.Charge charge = client(baseUrl()).charge(1, 1999, "usd");

        assertThat(charge).isEqualTo(new PaymentsClient.Charge("ch_1", "succeeded"));
    }

    @Test
    void errorStatusesBecomePaymentExceptions() {
        status = 503;

        assertThatThrownBy(() -> client(baseUrl()).charge(1, 1999, "usd"))
                .isInstanceOf(PaymentException.class)
                .hasMessage("payments returned HTTP 503");
    }

    @Test
    void readTimeoutsBecomePaymentExceptions() {
        // Longer than the read timeout: payments accepted the connection but never answered in time.
        delayMs = 5_000;

        assertThatThrownBy(() -> client(baseUrl()).charge(1, 1999, "usd"))
                .isInstanceOf(PaymentException.class)
                .hasMessage("payments call timed out");
    }

    @Test
    void unreadableChargesBecomePaymentExceptions() {
        body = "<html>upstream proxy error</html>";

        assertThatThrownBy(() -> client(baseUrl()).charge(1, 1999, "usd"))
                .isInstanceOf(PaymentException.class)
                .hasMessage("payments call failed");
    }

    @Test
    void refusedConnectionsBecomePaymentExceptions() throws IOException {
        int closedPort;
        try (ServerSocket socket = new ServerSocket(0)) {
            closedPort = socket.getLocalPort();
        }

        assertThatThrownBy(() -> client("http://127.0.0.1:" + closedPort).charge(1, 1999, "usd"))
                .isInstanceOf(PaymentException.class)
                .hasMessage("payments call failed");
    }
}
