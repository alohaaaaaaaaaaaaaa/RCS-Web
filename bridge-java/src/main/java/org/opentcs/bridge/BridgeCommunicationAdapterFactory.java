// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import static java.util.Objects.requireNonNull;

import jakarta.inject.Inject;
import org.opentcs.data.model.Vehicle;
import org.opentcs.drivers.vehicle.VehicleCommAdapterDescription;
import org.opentcs.drivers.vehicle.VehicleCommAdapterFactory;

/**
 * 桥接适配器工厂：只为带有 bridge:url 属性的车辆提供适配器。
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
    return vehicle.getProperties().containsKey("bridge:url");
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
