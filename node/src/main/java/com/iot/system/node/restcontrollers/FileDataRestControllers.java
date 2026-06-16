package com.iot.system.node.restcontrollers;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.DTO.FileDataDTO;
import com.iot.system.node.domain.FileData;
import com.iot.system.node.repository.FileDataRepository;
import com.iot.system.node.service.DataService;
import com.iot.system.node.service.PeerService;
import org.json.JSONObject;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.multipart.MultipartFile;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;

@CrossOrigin(origins = "*")
@RestController
@RequestMapping("${node.base-path}/filedata")
public class FileDataRestControllers {

    @Autowired
    FileDataRepository fileDataRepository;

    @Autowired
    DataService dataService;

    @Autowired
    PeerService peerService;

    @RequestMapping(value = "/lista", method = RequestMethod.GET)
    public List<FileDataDTO> getAll() {
        List<FileDataDTO> datas = new ArrayList<>();
        for (FileData fileData : fileDataRepository.findAll()) {
            FileDataDTO fileDataDTO = new FileDataDTO();
            fileDataDTO.setId(fileData.getId());
            fileDataDTO.setObject(fileData.getObject());
            fileDataDTO.setDatas(fileData.getDatas());
            datas.add(fileDataDTO);
        }
        return datas;
    }

    @RequestMapping(value = "/remove", method = RequestMethod.DELETE)
    public boolean removeByObject(@RequestParam String object) {
        fileDataRepository.removeByObject(object);
        return fileDataRepository.findByObject(object) == null;
    }

    @RequestMapping(value = "/aggiungi", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public void post(@RequestParam("id") String id,
                     @RequestParam("object") String object,
                     @RequestParam("datas") MultipartFile file) throws IOException {
        FileData fileData = new FileData();
        fileData.setId(id);
        fileData.setObject(object);
        fileData.setDatas(file.getBytes());
        fileDataRepository.save(fileData);
    }

    @RequestMapping(value = "/object", method = RequestMethod.GET)
    public byte[] findByObj(@RequestParam String object) throws Exception {
        BlockDTO[] blockDTOS = peerService.collectBlocks(object);
        BlockDTO[] originals = dataService.AONTapplication(blockDTOS, dataService.getF(), dataService.getK());
        Object returned = dataService.fragmentation(originals, dataService.getF(), dataService.getK(), dataService.getE());
        byte[] req = (byte[]) returned;
        String request = new String(req);

        JSONObject jsonObject = new JSONObject(request);
        String datasValue = jsonObject.get("datas").toString();
        return Base64.getDecoder().decode(datasValue);
    }
}
