package com.iot.system.node.restcontrollers;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.DTO.DataDTO;
import com.iot.system.node.domain.Data;
import com.iot.system.node.repository.DataRepository;
import com.iot.system.node.service.DataService;
import com.iot.system.node.service.PeerService;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.*;

import java.util.ArrayList;
import java.util.List;

@CrossOrigin(origins = "*")
@RestController
@RequestMapping("${node.base-path}/data")
public class DataRestControllers {

    @Autowired
    DataRepository dataRepository;

    @Autowired
    DataService dataService;

    @Autowired
    PeerService peerService;

    @RequestMapping(value = "/lista", method = RequestMethod.GET)
    public List<DataDTO> getAll() {
        List<DataDTO> datas = new ArrayList<>();
        for (Data data : dataRepository.findAll()) {
            DataDTO dataDTO = new DataDTO();
            dataDTO.setId(data.getId());
            dataDTO.setObject(data.getObject());
            dataDTO.setBody(data.getBody());
            datas.add(dataDTO);
        }
        return datas;
    }

    @RequestMapping(value = "/object", method = RequestMethod.GET)
    public String findByObj(@RequestParam String object) throws Exception {
        BlockDTO[] blockDTOS = peerService.collectBlocks(object);
        BlockDTO[] originals = dataService.AONTapplication(blockDTOS, dataService.getF(), dataService.getK());
        Object returned = dataService.fragmentation(originals, dataService.getF(), dataService.getK(), dataService.getE());
        byte[] req = (byte[]) returned;
        return new String(req);
    }

    @RequestMapping(value = "/remove", method = RequestMethod.DELETE)
    public boolean removeByObject(@RequestParam String object) {
        dataRepository.removeByObject(object);
        return dataRepository.findByObject(object) == null;
    }

    @RequestMapping(value = "/aggiungi", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public void post(@RequestBody DataDTO dataDTO) {
        Data newData = new Data();
        newData.setId(dataDTO.getId());
        newData.setObject(dataDTO.getObject());
        newData.setBody(dataDTO.getBody());
        dataRepository.save(newData);
    }
}
