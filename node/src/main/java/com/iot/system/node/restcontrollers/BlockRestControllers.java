package com.iot.system.node.restcontrollers;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.domain.Block;
import com.iot.system.node.repository.BlockRepository;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.web.bind.annotation.*;

import java.util.Optional;

@CrossOrigin(origins = "*")
@RestController
@RequestMapping("${node.base-path}/block")
public class BlockRestControllers {

    @Autowired
    BlockRepository blockRepository;

    @RequestMapping(value = "/adding", method = RequestMethod.POST)
    public String posting(@RequestBody BlockDTO blockDTO) {
        Block newBlock = new Block();
        newBlock.setId(blockDTO.getId());
        newBlock.setBlock(blockDTO.getBlock());
        newBlock.setF(blockDTO.getF());
        newBlock = blockRepository.save(newBlock);
        return newBlock.getId();
    }

    @RequestMapping(value = "/id", method = RequestMethod.GET)
    public BlockDTO getById(@RequestParam String id) {
        BlockDTO blockDTO = new BlockDTO();
        Optional<Block> optionalBlock = blockRepository.findById(id);
        if (optionalBlock.isPresent()) {
            Block block = optionalBlock.get();
            blockDTO.setId(block.getId());
            blockDTO.setF(block.getF());
            blockDTO.setBlock(block.getBlock());
        } else {
            blockDTO.setId("0");
            blockDTO.setF(0);
            blockDTO.setBlock(null);
        }
        return blockDTO;
    }
}
