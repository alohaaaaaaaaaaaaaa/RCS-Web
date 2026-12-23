// SPDX-License-Identifier: AGPL-3.0-or-later
package org.rcsweb.dispatch;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.util.Map;
import java.util.concurrent.TimeUnit;
import static org.rcsweb.dispatch.AdmissionServer.*;

/** Exercises the authenticated loopback transport and the monotonic expiry rules. */
public final class AdmissionServerTest {
  private static final String CAR = "uagv/v2/fleet/1";
  private static final Registration AT_A = new Registration(CAR, "A", "floor");
  private static final ObjectMapper JSON = new ObjectMapper();
  private final AdmissionServer server = new AdmissionServer(
      new InetSocketAddress("127.0.0.1", 0), "test-key");
  private final HttpClient http = HttpClient.newHttpClient();

  public static void main(String[] args) throws Exception {
    long base = 100_000;
    long ms = TimeUnit.MILLISECONDS.toNanos(1);
    var valid = new Update(PROTOCOL, "test", base * 1000,
        Map.of(CAR, new Permit(base * 1000, base + 1400, "A", "floor")));
    var snap = validate(valid, 1, base + 400, 0);
    assert snap.allows(null, 0);
    assert snap.allows(AT_A, 999 * ms);
    assert !snap.allows(new Registration("other", "A", "floor"), 0);
    assert !snap.allows(new Registration(CAR, "B", "floor"), 0);
    assert !snap.allows(new Registration(CAR, "A", "other"), 0);
    assert !snap.allows(AT_A, 1000 * ms);
    assert !snap.allows(null, 1600 * ms);
    assert validate(valid, 1, base + 1500, 0) == null;
    assert validate(valid, 1, base - 300, 0) == null;
    var extended = new Update(PROTOCOL, "test", base * 1000,
        Map.of(CAR, new Permit(base * 1000, base + 5001, "A", null)));
    assert validate(extended, 1, base, 0) == null;
    var delayed = new Update(PROTOCOL, "test", base * 1000,
        Map.of(CAR, new Permit((base - 4500) * 1000, base + 5000, "A", null)));
    var qr = validate(delayed, 1, base, 0);
    assert qr.allows(AT_A, 499 * ms);
    assert !qr.allows(AT_A, 500 * ms);
    assert !validate(delayed, (base - 4000) * 1000, base, 0).allows(AT_A, 0);
    new AdmissionServerTest().exerciseSession();
  }

  private HttpResponse<String> call(String body, String key) throws Exception {
    var req = HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + server.port() + PATH))
        .header("X-Api-Access-Key", key);
    if (body != null) req.PUT(HttpRequest.BodyPublishers.ofString(body));
    return http.send(req.build(), HttpResponse.BodyHandlers.ofString());
  }

  private void exerciseSession() throws Exception {
    try {
      server.initialize();
      assert !server.allowed(null);
      assert call(null, "wrong").statusCode() == 403;
      assert call("null", "test-key").statusCode() == 400;
      Status status = JSON.readValue(call(null, "test-key").body(), Status.class);
      assert !status.ready() && status.issuedUs() == 0;
      long now = System.currentTimeMillis();
      var update = new Update(PROTOCOL, status.instance(), now * 1000,
          Map.of(CAR, new Permit(now * 1000, now + 5000, "A", "floor")));
      String data = JSON.writeValueAsString(update);
      var accepted = call(data, "test-key");
      assert accepted.statusCode() == 200;
      assert JSON.readValue(accepted.body(), Status.class).issuedUs() == update.issuedUs();
      assert server.allowed(null) && server.allowed(AT_A);
      assert call(data, "test-key").statusCode() == 409;
      var revoke = new Update(PROTOCOL, status.instance(), now * 1000 + 1, Map.of());
      assert call(JSON.writeValueAsString(revoke), "test-key").statusCode() == 200;
      assert !server.allowed(AT_A) && server.allowed(null);
      server.terminate();
      assert !server.allowed(null);
      server.initialize();
      assert call(data, "test-key").statusCode() == 409;
      assert !server.allowed(AT_A);
      Status next = JSON.readValue(call(null, "test-key").body(), Status.class);
      var replay = new Update(PROTOCOL, next.instance(), System.currentTimeMillis() * 1000,
          update.permits());
      assert call(JSON.writeValueAsString(replay), "test-key").statusCode() == 200;
      assert !server.allowed(AT_A) && server.allowed(null);
    } finally {
      server.terminate();
      http.close();
    }
  }
}
