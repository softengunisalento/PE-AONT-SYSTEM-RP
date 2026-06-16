package com.iot.system.node.restcontrollers;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.DTO.DataDTO;
import com.iot.system.node.domain.Data;
import com.iot.system.node.domain.FileData;
import com.iot.system.node.repository.DataRepository;
import com.iot.system.node.repository.FileDataRepository;
import com.iot.system.node.service.DataService;
import com.iot.system.node.service.PeerService;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.multipart.MultipartFile;

import java.nio.charset.StandardCharsets;
import java.util.Base64;
import java.util.HashMap;
import java.util.Map;

/**
 * Benchmark endpoints for PE-AONT performance measurement. These exist on
 * every node (previously only on nodo01) so that benchmarks can target any
 * peer. All endpoints return JSON with timing/throughput metrics.
 *
 * Path layout matches the original system for backward compatibility with
 * existing test scripts:
 *   {base-path}/data/benchmark/process                    -- full pipeline (JSON)
 *   {base-path}/data/benchmark/multipart                  -- full pipeline (file)
 *   {base-path}/data/benchmark/fragmentation              -- core only (JSON)
 *   {base-path}/data/benchmark/fragmentation-full         -- e=k baseline (JSON)
 *   {base-path}/data/benchmark/fragmentation-breakdown    -- per-phase (JSON)
 *   {base-path}/filedata/benchmark/fragmentation          -- core only (file)
 *   {base-path}/filedata/benchmark/fragmentation-full     -- e=k baseline (file)
 *   {base-path}/filedata/benchmark/fragmentation-breakdown -- per-phase (file)
 */
@CrossOrigin(origins = "*")
@RestController
@RequestMapping("${node.base-path}")
public class BenchmarkRestControllers {

    @Autowired
    DataRepository dataRepository;

    @Autowired
    FileDataRepository fileDataRepository;

    @Autowired
    DataService dataService;

    @Autowired
    PeerService peerService;

    // ---------- Full pipeline (JSON) ----------

    @RequestMapping(value = "/data/benchmark/process", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkProcess(@RequestBody DataDTO dataDTO) {
        try {
            long startTime = System.nanoTime();

            Data newData = new Data();
            newData.setId(dataDTO.getId());
            newData.setObject(dataDTO.getObject());
            newData.setBody(dataDTO.getBody());
            dataRepository.save(newData);

            String jsonReq = buildJsonBody(dataDTO);
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            dataRepository.removeByObject(dataDTO.getObject());
            peerService.distributeAndRegister(transformed, dataDTO.getObject());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;

            Map<String, Object> response = baseResponse(dataDTO.getObject(), inputDataSize, durationMs);
            response.put("note", "Complete PE-AONT processing identical to TimerTask workflow");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Full pipeline (multipart) ----------

    @RequestMapping(value = "/data/benchmark/multipart", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkMultipart(
            @RequestParam("id") String id,
            @RequestParam("object") String object,
            @RequestParam("file") MultipartFile file) {
        try {
            long startTime = System.nanoTime();

            FileData newFileData = new FileData();
            newFileData.setId(id);
            newFileData.setObject(object);
            byte[] fileBytes = file.getBytes();
            newFileData.setDatas(fileBytes);
            fileDataRepository.save(newFileData);

            String jsonReq = "{\"id\":\"" + id + "\","
                    + "\"object\":\"" + object + "\","
                    + "\"datas\":\"" + Base64.getEncoder().encodeToString(fileBytes) + "\"}";
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            fileDataRepository.removeByObject(object);
            peerService.distributeAndRegister(transformed, object);

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;

            Map<String, Object> response = baseResponse(object, inputDataSize, durationMs);
            response.put("filename", file.getOriginalFilename());
            response.put("note", "Complete PE-AONT file processing identical to TimerTask workflow");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Core only (JSON) ----------

    @RequestMapping(value = "/data/benchmark/fragmentation", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFragmentation(@RequestBody DataDTO dataDTO) {
        try {
            long startTime = System.nanoTime();
            String jsonReq = buildJsonBody(dataDTO);
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;
            return ResponseEntity.ok(coreResponse(dataDTO.getObject(), inputDataSize, durationMs, transformed,
                    dataService.getE(), "Pure fragmentation + AONT transformation only (no storage/network)"));
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Full-encryption baseline (JSON), e = k ----------

    @RequestMapping(value = "/data/benchmark/fragmentation-full", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFragmentationFull(@RequestBody DataDTO dataDTO) {
        try {
            long startTime = System.nanoTime();
            String jsonReq = buildJsonBody(dataDTO);
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getK());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;
            Map<String, Object> response = coreResponse(dataDTO.getObject(), inputDataSize, durationMs, transformed,
                    dataService.getK(),
                    "Full-encryption AONT baseline: every ciphertext-bearing fragment is encrypted before the AONT XOR pass.");
            response.put("scheme", "full-encryption-AONT-baseline");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Per-phase breakdown (JSON) ----------

    @RequestMapping(value = "/data/benchmark/fragmentation-breakdown", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFragmentationBreakdown(@RequestBody DataDTO dataDTO) {
        try {
            String jsonReq = buildJsonBody(dataDTO);
            Map<String, Object> breakdown = dataService.fragmentationWithBreakdown(
                    jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            return ResponseEntity.ok(breakdownResponse(dataDTO.getObject(), breakdown,
                    "Phase-wise Core-mode breakdown: split / AES / padding+assembly / AONT XOR."));
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Core only (multipart) ----------

    @RequestMapping(value = "/filedata/benchmark/fragmentation", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFileFragmentation(@RequestParam("file") MultipartFile file) {
        try {
            long startTime = System.nanoTime();
            byte[] fileData = file.getBytes();
            String jsonReq = "{\"datas\":\"" + Base64.getEncoder().encodeToString(fileData) + "\"}";
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;
            return ResponseEntity.ok(coreResponse(null, inputDataSize, durationMs, transformed,
                    dataService.getE(), "Pure file fragmentation + AONT transformation (no storage/network)"));
        } catch (Exception ex) {
            return error(ex);
        }
    }

    @RequestMapping(value = "/filedata/benchmark/fragmentation-full", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFileFragmentationFull(@RequestParam("file") MultipartFile file) {
        try {
            long startTime = System.nanoTime();
            byte[] fileData = file.getBytes();
            String jsonReq = "{\"datas\":\"" + Base64.getEncoder().encodeToString(fileData) + "\"}";
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getK());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;
            Map<String, Object> response = coreResponse(null, inputDataSize, durationMs, transformed,
                    dataService.getK(), "Full-encryption AONT baseline on multipart path.");
            response.put("scheme", "full-encryption-AONT-baseline");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    @RequestMapping(value = "/filedata/benchmark/fragmentation-breakdown", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFileFragmentationBreakdown(@RequestParam("file") MultipartFile file) {
        try {
            byte[] fileData = file.getBytes();
            String jsonReq = "{\"datas\":\"" + Base64.getEncoder().encodeToString(fileData) + "\"}";
            Map<String, Object> breakdown = dataService.fragmentationWithBreakdown(
                    jsonReq, dataService.getF(), dataService.getK(), dataService.getE());
            return ResponseEntity.ok(breakdownResponse(null, breakdown,
                    "Phase-wise Core-mode breakdown on multipart path."));
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- AES-only micro-benchmark ----------
    //
    // Pure AES-128-CBC encryption loop over the supplied payload, with no
    // fragmentation, no AONT, no storage and no peer distribution. Used to
    // establish the platform's intrinsic AES ceiling (ARM Crypto Extensions
    // vs AES-NI) so the rest of the PE-AONT measurements can be interpreted
    // against a known baseline.

    @RequestMapping(value = "/data/benchmark/aes-only", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkAesOnly(@RequestBody DataDTO dataDTO) {
        try {
            byte[] data = (dataDTO.getBody() == null ? "" : dataDTO.getBody()).getBytes(StandardCharsets.UTF_8);
            long start = System.nanoTime();
            byte[] ciphertext = DataService.encrypt(data, dataService.getSecretKey(), dataService.getIvParameterSpec());
            long end = System.nanoTime();
            double ms = (end - start) / 1_000_000.0;
            double throughput = (data.length / 1024.0 / 1024.0) / (ms / 1000.0);

            Map<String, Object> response = new HashMap<>();
            response.put("success", true);
            response.put("object", dataDTO.getObject());
            response.put("inputSizeBytes", data.length);
            response.put("ciphertextSizeBytes", ciphertext.length);
            response.put("encryptionTimeMs", ms);
            response.put("totalTimeMs", ms);
            response.put("throughputMB_s", throughput);
            response.put("throughputMBps", throughput);
            response.put("e_param", dataService.getE());
            response.put("k_param", dataService.getK());
            response.put("f_param", dataService.getF());
            response.put("scheme", "aes-only-baseline");
            response.put("note", "Pure AES-128-CBC encryption, no fragmentation, no AONT, no storage, no distribution.");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    @RequestMapping(value = "/filedata/benchmark/aes-only", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkFileAesOnly(@RequestParam("file") MultipartFile file) {
        try {
            byte[] data = file.getBytes();
            long start = System.nanoTime();
            byte[] ciphertext = DataService.encrypt(data, dataService.getSecretKey(), dataService.getIvParameterSpec());
            long end = System.nanoTime();
            double ms = (end - start) / 1_000_000.0;
            double throughput = (data.length / 1024.0 / 1024.0) / (ms / 1000.0);

            Map<String, Object> response = new HashMap<>();
            response.put("success", true);
            response.put("inputSizeBytes", data.length);
            response.put("ciphertextSizeBytes", ciphertext.length);
            response.put("encryptionTimeMs", ms);
            response.put("totalTimeMs", ms);
            response.put("throughputMB_s", throughput);
            response.put("throughputMBps", throughput);
            response.put("e_param", dataService.getE());
            response.put("k_param", dataService.getK());
            response.put("f_param", dataService.getF());
            response.put("scheme", "aes-only-baseline");
            response.put("note", "Pure AES-128-CBC encryption on raw multipart bytes, no fragmentation/AONT.");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- Full pipeline + full-encryption (e = k) baseline ----------
    //
    // Same workflow as /data/benchmark/process (MongoDB save + frag + AES +
    // AONT + remove + distribute + register), but the fragmentation step is
    // called with e = k so EVERY ciphertext-bearing fragment is encrypted.
    // This is the apples-to-apples baseline that lets the paper claim
    // "PE-AONT is X% faster than full-encryption AONT on the same testbed,
    // including storage and network".

    @RequestMapping(value = "/data/benchmark/process-full-encryption", method = RequestMethod.POST, consumes = MediaType.APPLICATION_JSON_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkProcessFullEncryption(@RequestBody DataDTO dataDTO) {
        try {
            long startTime = System.nanoTime();

            Data newData = new Data();
            newData.setId(dataDTO.getId());
            newData.setObject(dataDTO.getObject());
            newData.setBody(dataDTO.getBody());
            dataRepository.save(newData);

            String jsonReq = buildJsonBody(dataDTO);
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            // Force e = k at the algorithm boundary.
            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getK());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            dataRepository.removeByObject(dataDTO.getObject());
            peerService.distributeAndRegister(transformed, dataDTO.getObject());

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;

            Map<String, Object> response = baseResponse(dataDTO.getObject(), inputDataSize, durationMs);
            // Override e_param to reflect what was actually run.
            response.put("e_param", dataService.getK());
            response.put("scheme", "full-encryption-AONT-full-pipeline");
            response.put("note", "Full-encryption AONT (e = k) on the complete pipeline: MongoDB + frag + AES + AONT + distribute.");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    @RequestMapping(value = "/data/benchmark/multipart-full-encryption", method = RequestMethod.POST, consumes = MediaType.MULTIPART_FORM_DATA_VALUE)
    public ResponseEntity<Map<String, Object>> benchmarkMultipartFullEncryption(
            @RequestParam("id") String id,
            @RequestParam("object") String object,
            @RequestParam("file") MultipartFile file) {
        try {
            long startTime = System.nanoTime();

            FileData newFileData = new FileData();
            newFileData.setId(id);
            newFileData.setObject(object);
            byte[] fileBytes = file.getBytes();
            newFileData.setDatas(fileBytes);
            fileDataRepository.save(newFileData);

            String jsonReq = "{\"id\":\"" + id + "\","
                    + "\"object\":\"" + object + "\","
                    + "\"datas\":\"" + Base64.getEncoder().encodeToString(fileBytes) + "\"}";
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            // Force e = k at the algorithm boundary.
            Object returned = dataService.fragmentation(jsonReq, dataService.getF(), dataService.getK(), dataService.getK());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original, dataService.getF(), dataService.getK());

            fileDataRepository.removeByObject(object);
            peerService.distributeAndRegister(transformed, object);

            long endTime = System.nanoTime();
            double durationMs = (endTime - startTime) / 1_000_000.0;

            Map<String, Object> response = baseResponse(object, inputDataSize, durationMs);
            response.put("filename", file.getOriginalFilename());
            response.put("e_param", dataService.getK());
            response.put("scheme", "full-encryption-AONT-full-pipeline");
            response.put("note", "Full-encryption AONT (e = k) on the complete multipart pipeline.");
            return ResponseEntity.ok(response);
        } catch (Exception ex) {
            return error(ex);
        }
    }

    // ---------- helpers ----------

    private String buildJsonBody(DataDTO dataDTO) {
        return "{\"id\":\"" + dataDTO.getId() + "\","
                + "\"object\":\"" + dataDTO.getObject() + "\","
                + "\"body\":\"" + dataDTO.getBody() + "\"}";
    }

    private Map<String, Object> baseResponse(String object, int inputDataSize, double durationMs) {
        Map<String, Object> response = new HashMap<>();
        response.put("success", true);
        response.put("object", object);
        response.put("inputSizeBytes", inputDataSize);
        response.put("processingTimeMs", durationMs);
        response.put("throughputMB_s", throughputMBps(inputDataSize, durationMs));
        response.put("e_param", dataService.getE());
        response.put("k_param", dataService.getK());
        response.put("f_param", dataService.getF());
        return response;
    }

    private Map<String, Object> coreResponse(String object, int inputDataSize, double durationMs,
                                             BlockDTO[] transformed, int eParam, String note) {
        // Core-mode endpoints wrap fragmentation + partial AES + AONT in a single
        // timer (the entire `dataService.fragmentation(...)` call). The two
        // sub-phases are NOT separately measured here; clients that need the
        // per-phase split must call the breakdown endpoint, which uses
        // System.nanoTime() probes inside DataService.fragmentationWithBreakdown.
        Map<String, Object> response = new HashMap<>();
        response.put("success", true);
        if (object != null) response.put("object", object);
        response.put("inputSizeBytes", inputDataSize);
        response.put("coreTimeMs", durationMs);          // wraps frag + AES + AONT
        response.put("totalTimeMs", durationMs);
        response.put("throughputMBps", throughputMBps(inputDataSize, durationMs));
        response.put("fragmentsCreated", countFragments(transformed));
        response.put("fragmentsPerBlock", dataService.getF());
        response.put("totalBlocks", dataService.getK());
        response.put("e_param", eParam);
        response.put("k_param", dataService.getK());
        response.put("f_param", dataService.getF());
        response.put("note", note);
        return response;
    }

    private Map<String, Object> breakdownResponse(String object, Map<String, Object> breakdown, String note) {
        double p1 = (Double) breakdown.get("phase1_split_ms");
        double p2 = (Double) breakdown.get("phase2_aes_ms");
        double p3 = (Double) breakdown.get("phase3_assembly_ms");
        double p4 = (Double) breakdown.get("phase4_aont_ms");
        double total = (Double) breakdown.get("core_total_ms");
        int inputSize = (Integer) breakdown.get("inputSizeBytes");
        BlockDTO[] transformed = (BlockDTO[]) breakdown.get("transformed");

        Map<String, Object> response = new HashMap<>();
        response.put("success", true);
        if (object != null) response.put("object", object);
        response.put("inputSizeBytes", inputSize);
        response.put("e_param", dataService.getE());
        response.put("k_param", dataService.getK());
        response.put("f_param", dataService.getF());
        response.put("phase1_split_ms", p1);
        response.put("phase2_aes_ms", p2);
        response.put("phase3_assembly_ms", p3);
        response.put("phase4_aont_ms", p4);
        response.put("phase1_pct", (p1 / total) * 100.0);
        response.put("phase2_pct", (p2 / total) * 100.0);
        response.put("phase3_pct", (p3 / total) * 100.0);
        response.put("phase4_pct", (p4 / total) * 100.0);
        response.put("totalTimeMs", total);
        response.put("throughputMB_s", throughputMBps(inputSize, total));
        response.put("fragmentsCreated", countFragments(transformed));
        response.put("note", note);
        return response;
    }

    private static double throughputMBps(long sizeBytes, double durationMs) {
        if (durationMs <= 0) return 0.0;
        return (sizeBytes / 1024.0 / 1024.0) / (durationMs / 1000.0);
    }

    private static int countFragments(BlockDTO[] transformed) {
        int count = 0;
        for (BlockDTO block : transformed) {
            if (block != null && block.getBlock() != null) {
                count += block.getBlock().size();
            }
        }
        return count;
    }

    private static ResponseEntity<Map<String, Object>> error(Exception ex) {
        Map<String, Object> errorResponse = new HashMap<>();
        errorResponse.put("success", false);
        errorResponse.put("error", ex.getMessage());
        return ResponseEntity.status(HttpStatus.INTERNAL_SERVER_ERROR).body(errorResponse);
    }
}
