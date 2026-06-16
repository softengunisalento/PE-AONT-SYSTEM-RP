package com.iot.system.node.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

import java.util.List;

/**
 * Node identity + topology. `peers` is the ordered list of all nodes (including
 * self), where index i is the position in the distributed BlockDTO[] array
 * produced by fragmentation. `name` and `base-path` drive REST routing so a
 * single binary can be deployed as nodo01/02/03/04 by changing env vars.
 */
@ConfigurationProperties(prefix = "node")
public class NodeProperties {

    private int id = 1;
    private String name = "nodo01";
    private String basePath = "/nodo01";
    private List<String> peers = List.of(
            "http://nodo01:8080/nodo01",
            "http://nodo02:8080/nodo02",
            "http://nodo03:8080/nodo03",
            "http://nodo04:8080/nodo04"
    );
    private String registerUrl = "http://register:8080/register/registro";
    private Timer timer = new Timer();
    private boolean jsonMode = false;

    public int getId() { return id; }
    public void setId(int id) { this.id = id; }

    public String getName() { return name; }
    public void setName(String name) { this.name = name; }

    public String getBasePath() { return basePath; }
    public void setBasePath(String basePath) { this.basePath = basePath; }

    public List<String> getPeers() { return peers; }
    public void setPeers(List<String> peers) { this.peers = peers; }

    public String getRegisterUrl() { return registerUrl; }
    public void setRegisterUrl(String registerUrl) { this.registerUrl = registerUrl; }

    public Timer getTimer() { return timer; }
    public void setTimer(Timer timer) { this.timer = timer; }

    public boolean isJsonMode() { return jsonMode; }
    public void setJsonMode(boolean jsonMode) { this.jsonMode = jsonMode; }

    public static class Timer {
        private boolean enabled = true;
        private long periodMs = 20_000L;

        public boolean isEnabled() { return enabled; }
        public void setEnabled(boolean enabled) { this.enabled = enabled; }

        public long getPeriodMs() { return periodMs; }
        public void setPeriodMs(long periodMs) { this.periodMs = periodMs; }
    }
}
