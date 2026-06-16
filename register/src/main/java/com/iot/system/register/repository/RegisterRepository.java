package com.iot.system.register.repository;

import com.iot.system.register.domain.Register;
import org.springframework.data.mongodb.repository.MongoRepository;

public interface RegisterRepository extends MongoRepository<Register, String> {
    Register findByObject(String object);
}
