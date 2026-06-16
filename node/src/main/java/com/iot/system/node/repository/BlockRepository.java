package com.iot.system.node.repository;

import com.iot.system.node.domain.Block;
import org.springframework.data.mongodb.repository.MongoRepository;
import org.springframework.stereotype.Repository;

import java.util.Optional;

@Repository
public interface BlockRepository extends MongoRepository<Block, String> {
    Optional<Block> findById(String id);
}
