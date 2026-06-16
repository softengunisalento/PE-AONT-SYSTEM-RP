package com.iot.system.node.DTO;

import java.util.ArrayList;

public class BlockDTO {
    String id;
    private ArrayList<byte[]> block;
    private int f;

    public String getId() {
        return id;
    }

    public void setId(String id) {
        this.id = id;
    }

    public ArrayList<byte[]> getBlock() {
        return block;
    }

    public void setBlock(ArrayList<byte[]> block) {
        this.block = block;
    }

    public int getF() {
        return f;
    }

    public void setF(int f) {
        this.f = f;
    }
}
