// SPDX-FileCopyrightText: 2026 Elton Pang
// SPDX-License-Identifier: AGPL-3.0-or-later
package org.opentcs.bridge;

import com.google.inject.assistedinject.FactoryModuleBuilder;
import org.opentcs.customizations.kernel.KernelInjectionModule;

/**
 * Guice 模块：把桥接适配器工厂注册进 kernel 的车辆适配器集合。
 */
public class BridgeCommAdapterModule
    extends
      KernelInjectionModule {

  public BridgeCommAdapterModule() {
  }

  @Override
  protected void configure() {
    install(new FactoryModuleBuilder().build(BridgeAdapterComponentsFactory.class));
    vehicleCommAdaptersBinder().addBinding().to(BridgeCommunicationAdapterFactory.class);
  }
}
