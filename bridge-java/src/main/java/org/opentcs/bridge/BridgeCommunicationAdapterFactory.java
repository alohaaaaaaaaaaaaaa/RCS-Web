// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import static java.util.Objects.requireNonNull;

import jakarta.inject.Inject;
import org.opentcs.data.model.Vehicle;
import org.opentcs.drivers.vehicle.VehicleCommAdapterDescription;
import org.opentcs.drivers.vehicle.VehicleCommAdapterFactory;

/**
 * 桥接适配器工厂：只对显式选择 HTTP 仿真的车辆开放，连接配置由内核进程提供。
 */
public class BridgeCommunicationAdapterFactory
    implements
      VehicleCommAdapterFactory {

  private final BridgeAdapterComponentsFactory componentsFactory;
  private boolean initialized;

  @Inject
  public BridgeCommunicationAdapterFactory(BridgeAdapterComponentsFactory componentsFactory) {
    this.componentsFactory = requireNonNull(componentsFactory, "componentsFactory");
  }

  @Override
  public void initialize() {
    initialized = true;
  }

  @Override
  public boolean isInitialized() {
    return initialized;
  }

  @Override
  public void terminate() {
    initialized = false;
  }

  @Override
  public VehicleCommAdapterDescription getDescription() {
    return new BridgeCommunicationAdapterDescription();
  }

  @Override
  public boolean providesAdapterFor(Vehicle vehicle) {
    requireNonNull(vehicle, "vehicle");
    return BridgeCommAdapter.isConfigured(vehicle, System.getenv());
  }

  @Override
  public BridgeCommAdapter getAdapterFor(Vehicle vehicle) {
    requireNonNull(vehicle, "vehicle");
    if (!providesAdapterFor(vehicle)) {
      return null;
    }
    return componentsFactory.createBridgeCommAdapter(vehicle);
  }
}
