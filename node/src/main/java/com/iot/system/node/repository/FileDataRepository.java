package com.iot.system.node.repository;

import com.iot.system.node.domain.FileData;
import org.springframework.data.mongodb.repository.MongoRepository;
import org.springframework.stereotype.Repository;

@Repository
public interface FileDataRepository extends MongoRepository<FileData, String> {
    void removeByObject(String object);
    FileData findByObject(String object);
}
