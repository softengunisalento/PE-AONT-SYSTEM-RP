package com.iot.system.node.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * Observability/benchmark flags. `enabled` toggles the per-iteration CSV write
 * in the TimerTask path; `debug` enables verbose println logging inside the
 * PE-AONT pipeline. Both default to false so production runs are silent.
 */
@ConfigurationProperties(prefix = "benchmark")
public class BenchmarkProperties {

    private boolean enabled = false;
    private String csvFile = "/benchmark/node_benchmark.csv";
    private boolean debug = false;

    public boolean isEnabled() { return enabled; }
    public void setEnabled(boolean enabled) { this.enabled = enabled; }

    public String getCsvFile() { return csvFile; }
    public void setCsvFile(String csvFile) { this.csvFile = csvFile; }

    public boolean isDebug() { return debug; }
    public void setDebug(boolean debug) { this.debug = debug; }
}
