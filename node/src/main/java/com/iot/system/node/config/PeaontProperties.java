package com.iot.system.node.config;

import org.springframework.boot.context.properties.ConfigurationProperties;

/**
 * PE-AONT algorithm parameters. Bound from `peaont.*` in application.yml so they
 * can be overridden at runtime via env vars (PEAONT_L, PEAONT_F, PEAONT_K, PEAONT_E)
 * without recompiling. Replaces the `public static final int l/f/k/e` constants
 * that previously lived in DataService.java and required a sed+rebuild cycle to
 * change.
 */
@ConfigurationProperties(prefix = "peaont")
public class PeaontProperties {

    private int l = 7;
    private int f = 2;
    private int k = 4;
    private int e = 2;
    private String aesKey = "1234567890123456";
    private String iv = "1234567890123456";

    public int getL() { return l; }
    public void setL(int l) { this.l = l; }

    public int getF() { return f; }
    public void setF(int f) { this.f = f; }

    public int getK() { return k; }
    public void setK(int k) { this.k = k; }

    public int getE() { return e; }
    public void setE(int e) { this.e = e; }

    public String getAesKey() { return aesKey; }
    public void setAesKey(String aesKey) { this.aesKey = aesKey; }

    public String getIv() { return iv; }
    public void setIv(String iv) { this.iv = iv; }
}
