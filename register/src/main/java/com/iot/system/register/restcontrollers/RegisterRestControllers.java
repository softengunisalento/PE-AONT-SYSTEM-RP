package com.iot.system.register.restcontrollers;

import com.iot.system.register.DTO.RegisterDTO;
import com.iot.system.register.domain.Register;
import com.iot.system.register.repository.RegisterRepository;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.web.bind.annotation.*;

@CrossOrigin(origins = "*")
@RestController
@RequestMapping("register/registro")
public class RegisterRestControllers {

    @Autowired
    RegisterRepository registerRepository;

    @RequestMapping(value = "/adding", method = RequestMethod.POST)
    public void posting(@RequestBody RegisterDTO registerDTO) {
        Register newRegister = new Register();
        newRegister.setId(registerDTO.getId());
        newRegister.setObject(registerDTO.getObject());
        newRegister.setIds(registerDTO.getIds());
        registerRepository.save(newRegister);
    }

    @RequestMapping(value = "/object", method = RequestMethod.GET)
    public RegisterDTO findByObject(@RequestParam String object) {
        Register result = registerRepository.findByObject(object);
        RegisterDTO registerDTO = new RegisterDTO();
        registerDTO.setId(result.getId());
        registerDTO.setObject(result.getObject());
        registerDTO.setIds(result.getIds());
        return registerDTO;
    }
}
