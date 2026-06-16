package com.iot.system.node.domain;

import org.springframework.data.annotation.Id;
import org.springframework.data.mongodb.core.mapping.Document;

import java.util.ArrayList;

@Document("Block")
public class Block {
    @Id
    String id;
    ArrayList<byte[]> block;
    int f;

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
