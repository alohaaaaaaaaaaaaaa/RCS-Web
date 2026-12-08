// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import static java.util.Objects.requireNonNull;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.inject.assistedinject.Assisted;
import jakarta.inject.Inject;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ScheduledExecutorService;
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

/**
 * 桥接适配器（蓝图 §6.6）：把 kernel 的运动指令通过 HTTP 转发给 Python 协议服务，
 * 并周期拉取位姿/状态回写 kernel。Python 侧实现所有车厂协议，Java 侧保持极薄。
 *
 * 车辆属性：
 *   bridge:url            （必填）协议服务根地址，如 http://127.0.0.1:8000
 *   bridge:token          （可选）共享密钥
 *   bridge:initialPosition（可选）初始点位名
 */
public class BridgeCommAdapter
    extends
      BasicVehicleCommAdapter {

  private static final Logger LOG = LoggerFactory.getLogger(BridgeCommAdapter.class);
  private static final ObjectMapper JSON = new ObjectMapper();

  private final Vehicle vehicle;
  private final HttpClient http;
  private final Map<String, MovementCommand> inflight = new ConcurrentHashMap<>();

  private String bridgeUrl;
  private String bridgeToken;

  @Inject
  public BridgeCommAdapter(
      @Assisted
      Vehicle vehicle,
      @KernelExecutor
      ScheduledExecutorService kernelExecutor
  ) {
    super(new VehicleProcessModel(vehicle), 100, "CHARGE", kernelExecutor);
    this.vehicle = requireNonNull(vehicle, "vehicle");
    this.http = HttpClient.newBuilder()
        .version(HttpClient.Version.HTTP_1_1)
        .connectTimeout(Duration.ofSeconds(5))
        .build();
  }

  @Override
  public void initialize() {
    super.initialize();
    bridgeUrl = vehicle.getProperties().get("bridge:url");
    bridgeToken = vehicle.getProperties().get("bridge:token");

    String initial = vehicle.getProperties().get("bridge:initialPosition");
    if (bridgeUrl != null && initial != null) {
      getProcessModel().setPosition(initial);
    }
    getProcessModel().setState(Vehicle.State.IDLE);

    if (bridgeUrl != null) {
      getExecutor().scheduleWithFixedDelay(this::pollState, 1, 1, java.util.concurrent.TimeUnit.SECONDS);
      LOG.info("{}: bridge adapter initialized, url={}", getName(), bridgeUrl);
    }
    else {
      LOG.warn("{}: bridge:url not set, adapter will not connect", getName());
    }
  }

  @Override
  public void terminate() {
    super.terminate();
    inflight.clear();
  }

  @Override
  public void onVehiclePaused(boolean paused) {
    // M1：暂停语义由 kernel 侧维护，桥接协议 M5 再下发
  }

  @Override
  public ExplainedBoolean canProcess(TransportOrder order) {
    requireNonNull(order, "order");
    return new ExplainedBoolean(true, "Bridge adapter accepts all orders");
  }

  @Override
  protected synchronized void connectVehicle() {
  }

  @Override
  protected synchronized void disconnectVehicle() {
  }

  @Override
  protected synchronized boolean isVehicleConnected() {
    return bridgeUrl != null;
  }

  @Override
  public synchronized void sendCommand(MovementCommand cmd) {
    requireNonNull(cmd, "cmd");
    String commandId = UUID.randomUUID().toString();
    inflight.put(commandId, cmd);
    getExecutor().submit(() -> postCommand(commandId, cmd));
  }

  // ---------- 内部 ----------

  private void postCommand(String commandId, MovementCommand cmd) {
    try {
      java.util.Map<String, Object> body = new java.util.LinkedHashMap<>();
      body.put("commandId", commandId);
      body.put("vehicle", getName());
      body.put("sourcePoint", nameOrNull(cmd.getStep().getSourcePoint() == null
          ? null : cmd.getStep().getSourcePoint().getName()));
      body.put("destinationPoint", nameOrNull(cmd.getStep().getDestinationPoint() == null
          ? null : cmd.getStep().getDestinationPoint().getName()));
      body.put("pathName", nameOrNull(cmd.getStep().getPath() == null
          ? null : cmd.getStep().getPath().getName()));
      body.put("operation", cmd.getOperation());
      String json = JSON.writeValueAsString(body);
      String url = bridgeUrl + "/bridge/v1/vehicles/" + getName() + "/commands";
      LOG.info("{}: POST {} body={}", getName(), url, json);

      HttpRequest.Builder req = HttpRequest.newBuilder()
          .uri(URI.create(url))
          .timeout(Duration.ofSeconds(10))
          .header("Content-Type", "application/json")
          .POST(HttpRequest.BodyPublishers.ofString(json, java.nio.charset.StandardCharsets.UTF_8));
      if (bridgeToken != null) {
        req.header("X-Bridge-Token", bridgeToken);
      }
      HttpResponse<String> resp = http.send(req.build(), HttpResponse.BodyHandlers.ofString());
      if (resp.statusCode() >= 400) {
        throw new RuntimeException("HTTP " + resp.statusCode() + ": " + resp.body());
      }
    }
    catch (Exception e) {
      LOG.warn("{}: forwarding command {} failed: {}", getName(), commandId, e.getMessage());
      MovementCommand failed = inflight.remove(commandId);
      if (failed != null) {
        getProcessModel().commandFailed(failed);
      }
    }
  }

  private void pollState() {
    if (bridgeUrl == null) {
      return;
    }
    try {
      HttpRequest.Builder req = HttpRequest.newBuilder()
          .uri(URI.create(bridgeUrl + "/bridge/v1/vehicles/" + getName() + "/pull"))
          .timeout(Duration.ofSeconds(5));
      if (bridgeToken != null) {
        req.header("X-Bridge-Token", bridgeToken);
      }
      HttpResponse<String> resp = http.send(req.GET().build(), HttpResponse.BodyHandlers.ofString());
      if (resp.statusCode() != 200 || resp.body().isBlank()) {
        return;
      }
      JsonNode node = JSON.readTree(resp.body());

      String positionName = node.path("positionName").asText(null);
      if (!positionName.isBlank()) {
        getProcessModel().setPosition(positionName);
      }
      if (node.hasNonNull("x") && node.hasNonNull("y")) {
        getProcessModel().setPose(
            getProcessModel().getPose().withPosition(
                new Triple(node.get("x").asLong(), node.get("y").asLong(),
                    node.hasNonNull("z") ? node.get("z").asLong() : 0)
            )
        );
      }
      if (node.hasNonNull("orientationAngle")) {
        getProcessModel().setPose(
            getProcessModel().getPose().withOrientationAngle(node.get("orientationAngle").asDouble())
        );
      }
      String state = node.path("state").asText(null);
      if (state != null && !state.isBlank()) {
        getProcessModel().setState(Vehicle.State.valueOf(state));
      }

      JsonNode completedIds = node.path("completedCommandIds");
      if (completedIds.isArray()) {
        for (JsonNode idNode : completedIds) {
          String completed = idNode.asText();
          MovementCommand cmd = inflight.remove(completed);
          if (cmd != null) {
            getProcessModel().commandExecuted(cmd);
            LOG.debug("{}: command {} executed", getName(), completed);
          }
        }
      }
    }
    catch (Exception e) {
      LOG.debug("{}: poll failed: {}", getName(), e.getMessage());
    }
  }

  private static String nameOrNull(String value) {
    return value == null || value.isBlank() ? null : value;
  }
}
