// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import static java.util.Objects.requireNonNull;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.inject.assistedinject.Assisted;
import jakarta.inject.Inject;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import org.opentcs.customizations.kernel.KernelExecutor;
import org.opentcs.data.model.Triple;
import org.opentcs.data.model.Vehicle;
import org.opentcs.data.order.TransportOrder;
import org.opentcs.drivers.vehicle.BasicVehicleCommAdapter;
import org.opentcs.drivers.vehicle.MovementCommand;
import org.opentcs.drivers.vehicle.VehicleProcessModel;
import org.opentcs.util.ExplainedBoolean;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/** HTTP instant-movement simulator. Never use as a vehicle protocol or safety controller. */
public class BridgeCommAdapter extends BasicVehicleCommAdapter {
  private static final Logger LOG = LoggerFactory.getLogger(BridgeCommAdapter.class);
  private static final ObjectMapper JSON = new ObjectMapper();
  private static final HttpClient HTTP = HttpClient.newBuilder()
      .version(HttpClient.Version.HTTP_1_1)
      .connectTimeout(Duration.ofSeconds(3)).build();
  private static final Set<String> OPERATIONS = Set.of(
      MovementCommand.NO_OPERATION, MovementCommand.MOVE_OPERATION, MovementCommand.PARK_OPERATION);

  private final String endpoint;
  private final String token;
  private final String initialPosition;
  // One outstanding command. All access to mutable state is synchronized on the adapter.
  private ScheduledExecutorService worker;
  private boolean paused;
  private String pendingId;
  private MovementCommand pending;
  private long sentAt;

  @Inject
  public BridgeCommAdapter(
      @Assisted Vehicle vehicle, @KernelExecutor ScheduledExecutorService kernelExecutor
  ) {
    this(vehicle, kernelExecutor, System.getenv());
  }

  BridgeCommAdapter(Vehicle vehicle, ScheduledExecutorService kernelExecutor, Map<String, String> env) {
    super(new VehicleProcessModel(vehicle), 1, "CHARGE", kernelExecutor);
    if (!isConfigured(vehicle, env)) {
      throw new IllegalArgumentException("HTTP simulation requires explicit vehicle opt-in, URL and token");
    }
    // The model is importable and visible to operators. Never read a target URL or secret from it.
    endpoint = env.get("BRIDGE_SIM_URL").replaceFirst("/$", "") + "/bridge/v1/vehicles/"
        + URLEncoder.encode(vehicle.getName(), StandardCharsets.UTF_8).replace("+", "%20");
    token = env.get("BRIDGE_TOKEN");
    initialPosition = vehicle.getProperties().get("bridge:initialPosition");
    paused = vehicle.isPaused();
  }

  static boolean isConfigured(Vehicle vehicle, Map<String, String> env) {
    if (!"true".equals(vehicle.getProperties().get("bridge:simulation"))
        || !env.getOrDefault("BRIDGE_TOKEN", "").matches("[!-~]{32,}")
        || vehicle.getName().isBlank() || vehicle.getName().contains("/")
        || Set.of(".", "..").contains(vehicle.getName())) {
      return false;
    }
    try {
      URI uri = URI.create(env.getOrDefault("BRIDGE_SIM_URL", ""));
      return uri.getHost() != null && uri.getUserInfo() == null
          && uri.getQuery() == null && uri.getFragment() == null
          && (uri.getPath().isEmpty() || uri.getPath().equals("/"))
          && uri.getPort() != 0 && uri.getPort() <= 65535
          && ("https".equals(uri.getScheme()) || ("http".equals(uri.getScheme())
              && Set.of("localhost", "127.0.0.1", "[::1]").contains(uri.getHost())));
    }
    catch (IllegalArgumentException ignored) {
      return false;
    }
  }

  @Override
  public synchronized void initialize() {
    if (isInitialized()) {
      return;
    }
    super.initialize();
    if (initialPosition != null && !initialPosition.isBlank()) {
      getProcessModel().setPosition(initialPosition);
    }
    getProcessModel().setState(Vehicle.State.UNKNOWN);
  }

  @Override
  public synchronized void terminate() {
    disable();
    super.terminate();
  }

  @Override
  public synchronized void onVehiclePaused(boolean paused) {
    this.paused = paused;
  }

  @Override
  public synchronized ExplainedBoolean canProcess(TransportOrder order) {
    requireNonNull(order, "order");
    if (paused || !isVehicleConnected()) {
      return new ExplainedBoolean(false, "Simulation is paused or offline");
    }
    boolean supported = !order.getAllDriveOrders().isEmpty()
        && order.getAllDriveOrders().stream()
            .allMatch(d -> OPERATIONS.contains(d.getDestination().getOperation()));
    return new ExplainedBoolean(supported, "HTTP simulation only supports MOVE, NOP and PARK");
  }

  @Override
  public synchronized boolean canAcceptNextCommand() {
    return !paused && isVehicleConnected() && pending == null && super.canAcceptNextCommand();
  }

  @Override
  protected synchronized void connectVehicle() {
    // Blocking I/O must never run on the shared kernel executor.
    ScheduledExecutorService session = Executors.newSingleThreadScheduledExecutor(
        Thread.ofPlatform().daemon().name("bridge-sim-" + getName()).factory());
    worker = session;
    session.scheduleWithFixedDelay(() -> pollState(session), 0, 1, TimeUnit.SECONDS);
  }

  @Override
  protected synchronized void disconnectVehicle() {
    if (worker != null) {
      worker.shutdownNow();
      worker = null;
    }
    offline();
    clearCommandQueue();
  }

  @Override
  public synchronized void clearCommandQueue() {
    pending = null;
    pendingId = null;
    super.clearCommandQueue();
  }

  @Override
  protected synchronized boolean isVehicleConnected() {
    return isEnabled() && worker != null && getProcessModel().isCommAdapterConnected();
  }

  @Override
  public synchronized void sendCommand(MovementCommand cmd) {
    requireNonNull(cmd, "cmd");
    if (!canAcceptNextCommand() || !OPERATIONS.contains(cmd.getOperation())
        || !OPERATIONS.contains(cmd.getFinalOperation()) || !cmd.getStep().isExecutionAllowed()) {
      throw new IllegalArgumentException("Unsupported or currently disallowed simulation command");
    }
    ScheduledExecutorService session = worker;
    String id = UUID.randomUUID().toString();
    pending = cmd;
    pendingId = id;
    sentAt = System.nanoTime();
    session.execute(() -> postCommand(session, id, cmd));
  }

  private HttpRequest.Builder request(String path) {
    return HttpRequest.newBuilder(URI.create(endpoint + path))
        .timeout(Duration.ofSeconds(5)).header("X-Bridge-Token", token);
  }

  private static JsonNode exchange(HttpRequest request) throws IOException, InterruptedException {
    HttpResponse<String> response = HTTP.send(request, HttpResponse.BodyHandlers.ofString());
    if (response.statusCode() != 200) {
      throw new IOException("Unexpected HTTP status");
    }
    JsonNode body = JSON.readTree(response.body());
    if (body == null || !body.isObject()) {
      throw new IOException("Malformed simulation response");
    }
    return body;
  }

  private void postCommand(ScheduledExecutorService session, String id, MovementCommand cmd) {
    synchronized (this) {
      if (worker != session || !id.equals(pendingId)) {
        return;
      }
      if (paused || !isVehicleConnected()) {
        finishCommand(false);
        return;
      }
    }
    try {
      Map<String, Object> body = new LinkedHashMap<>();
      body.put("commandId", id);
      body.put("vehicle", getName());
      body.put("sourcePoint", cmd.getStep().getSourcePoint() == null
          ? null : cmd.getStep().getSourcePoint().getName());
      body.put("destinationPoint", cmd.getStep().getDestinationPoint().getName());
      body.put("pathName", cmd.getStep().getPath() == null ? null : cmd.getStep().getPath().getName());
      body.put("operation", cmd.getOperation());
      JsonNode response = exchange(request("/commands").header("Content-Type", "application/json")
          .POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(body))).build());
      if (!response.path("ok").isBoolean() || !response.path("ok").asBoolean()) {
        throw new IOException("Command not accepted");
      }
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
    catch (IOException | RuntimeException failure) {
      synchronized (this) {
        if (worker == session && id.equals(pendingId)) {
          offline();
        }
      }
    }
  }

  private void pollState(ScheduledExecutorService session) {
    try {
      JsonNode node = exchange(request("/pull").GET().build());
      Vehicle.State state = Vehicle.State.valueOf(node.path("state").asText(""));
      if ((state != Vehicle.State.IDLE && state != Vehicle.State.EXECUTING)
          || !node.path("completedCommandIds").isArray()) {
        throw new IOException("Unexpected simulation state");
      }
      synchronized (this) {
        if (worker != session) {
          return;
        }
        String position = node.path("positionName").asText("");
        if (!position.isBlank()) {
          getProcessModel().setPosition(position);
        }
        if (node.path("x").isNumber() && node.path("y").isNumber()) {
          getProcessModel().setPose(getProcessModel().getPose().withPosition(new Triple(
              node.get("x").asLong(), node.get("y").asLong(), node.path("z").asLong(0))));
        }
        if (node.path("orientationAngle").isNumber()) {
          getProcessModel().setPose(getProcessModel().getPose()
              .withOrientationAngle(node.get("orientationAngle").asDouble()));
        }
        getProcessModel().setState(state);
        getProcessModel().setCommAdapterConnected(true);
        for (JsonNode id : node.get("completedCommandIds")) {
          if (pending != null && pendingId.equals(id.textValue())) {
            finishCommand(true);
          }
        }
        if (pending != null && System.nanoTime() - sentAt > TimeUnit.SECONDS.toNanos(15)) {
          offline();
        }
      }
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
    catch (IOException | RuntimeException failure) {
      synchronized (this) {
        if (worker == session) {
          offline();
        }
      }
    }
  }

  private void offline() {
    if (getProcessModel().isCommAdapterConnected() && worker != null) {
      LOG.warn("{}: HTTP simulator disconnected", getName());
    }
    getProcessModel().setCommAdapterConnected(false);
    getProcessModel().setState(Vehicle.State.UNKNOWN);
    if (pending != null) {
      finishCommand(false);
    }
  }

  private void finishCommand(boolean completed) {
    MovementCommand command = pending;
    pending = null;
    pendingId = null;
    getSentCommands().remove(command);
    if (completed) {
      getProcessModel().commandExecuted(command);
    }
    else {
      getProcessModel().commandFailed(command);
    }
  }
}
