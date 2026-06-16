package com.iot.system.node.repository;

import com.iot.system.node.domain.Data;
import org.springframework.data.mongodb.repository.MongoRepository;
import org.springframework.stereotype.Repository;

@Repository
public interface DataRepository extends MongoRepository<Data, String> {
    Data findByObject(String object);
    void removeByObject(String object);
}
