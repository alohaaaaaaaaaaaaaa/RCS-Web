// SPDX-FileCopyrightText: The OpenTCS Web Authors
// SPDX-License-Identifier: MIT
package org.opentcs.bridge;

import org.opentcs.data.model.Vehicle;

/**
 * 桥接适配器组件工厂（Guice assisted inject）。
 */
public interface BridgeAdapterComponentsFactory {

  /**
   * Creates a new BridgeCommAdapter for the given vehicle.
   */
  BridgeCommAdapter createBridgeCommAdapter(Vehicle vehicle);
}
