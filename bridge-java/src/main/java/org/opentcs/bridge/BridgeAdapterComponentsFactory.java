// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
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
