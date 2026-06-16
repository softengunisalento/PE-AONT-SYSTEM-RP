package com.iot.system.node;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.DTO.DataDTO;
import com.iot.system.node.DTO.FileDataDTO;
import com.iot.system.node.config.BenchmarkProperties;
import com.iot.system.node.config.NodeProperties;
import com.iot.system.node.config.PeaontProperties;
import com.iot.system.node.service.DataService;
import com.iot.system.node.service.PeerService;
import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import org.json.JSONArray;
import org.json.JSONObject;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.http.HttpEntity;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.http.ResponseEntity;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestTemplate;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.util.Base64;
import java.util.Timer;
import java.util.TimerTask;

@SpringBootApplication
@EnableConfigurationProperties({PeaontProperties.class, NodeProperties.class, BenchmarkProperties.class})
public class NodeApplication {

    public static void main(String[] args) {
        SpringApplication.run(NodeApplication.class, args);
    }

    /**
     * Background processor that polls the local /data/lista (or /filedata/lista)
     * endpoint every `node.timer.period-ms` and runs the full PE-AONT pipeline
     * on any pending records. Replaces the inline TimerTask that used to live in
     * Nodo01Application/Nodo02Application/etc.
     *
     * Disabled by setting node.timer.enabled=false (or TIMER_ENABLED=false). Most
     * benchmark scenarios run with the timer off and drive work via the
     * synchronous /benchmark/* endpoints.
     */
    @Component
    static class PeaontTimerTask {

        @Autowired RestTemplate restTemplate;
        @Autowired DataService dataService;
        @Autowired PeerService peerService;
        @Autowired NodeProperties nodeProperties;
        @Autowired BenchmarkProperties benchmarkProperties;

        private Timer timer;

        @PostConstruct
        void start() {
            if (!nodeProperties.getTimer().isEnabled()) {
                System.out.println("[node] TimerTask disabled (node.timer.enabled=false)");
                return;
            }
            timer = new Timer("peaont-timer", true);
            timer.schedule(new TimerTask() {
                @Override public void run() { tick(); }
            }, 0L, nodeProperties.getTimer().getPeriodMs());
            System.out.printf("[node] TimerTask scheduled every %d ms (jsonMode=%s)%n",
                    nodeProperties.getTimer().getPeriodMs(), nodeProperties.isJsonMode());
        }

        @PreDestroy
        void stop() {
            if (timer != null) timer.cancel();
        }

        void tick() {
            try {
                String selfBase = "http://localhost:8080" + nodeProperties.getBasePath();
                if (nodeProperties.isJsonMode()) {
                    processJson(selfBase + "/data/lista");
                } else {
                    processFiles(selfBase + "/filedata/lista");
                }
            } catch (Exception ex) {
                ex.printStackTrace();
            }
        }

        private void processJson(String listUrl) throws Exception {
            JSONArray jsonArray = fetchList(listUrl);
            for (int i = 0; i < jsonArray.length(); i++) {
                JSONObject jsonObject = jsonArray.getJSONObject(i);
                DataDTO dataDTO = new DataDTO();
                dataDTO.setId(jsonObject.getString("id"));
                dataDTO.setObject(jsonObject.getString("object"));
                dataDTO.setBody(jsonObject.getString("body"));

                String jsonReq = "{ \"id\":\"" + dataDTO.getId() + "\","
                        + "\"object\":\"" + dataDTO.getObject() + "\","
                        + "\"body\":\"" + dataDTO.getBody() + "\"}";
                runPipeline(jsonReq, dataDTO.getObject(), "/data/remove");
            }
        }

        private void processFiles(String listUrl) throws Exception {
            JSONArray jsonArray = fetchList(listUrl);
            for (int i = 0; i < jsonArray.length(); i++) {
                JSONObject jsonObject = jsonArray.getJSONObject(i);
                FileDataDTO fileDataDTO = new FileDataDTO();
                fileDataDTO.setId(jsonObject.getString("id"));
                fileDataDTO.setObject(jsonObject.getString("object"));
                fileDataDTO.setDatas(Base64.getDecoder().decode(jsonObject.getString("datas")));

                String jsonReq = "{ \"id\":\"" + fileDataDTO.getId() + "\","
                        + "\"object\":\"" + fileDataDTO.getObject() + "\","
                        + "\"datas\":\"" + Base64.getEncoder().encodeToString(fileDataDTO.getDatas()) + "\"}";
                runPipeline(jsonReq, fileDataDTO.getObject(), "/filedata/remove");
            }
        }

        private void runPipeline(String jsonReq, String object, String removePath) throws Exception {
            long start = System.nanoTime();
            int inputDataSize = jsonReq.getBytes(StandardCharsets.UTF_8).length;

            Object returned = dataService.fragmentation(jsonReq,
                    dataService.getF(), dataService.getK(), dataService.getE());
            BlockDTO[] original = (BlockDTO[]) returned;
            BlockDTO[] transformed = dataService.AONTapplication(original,
                    dataService.getF(), dataService.getK());

            String urlRem = "http://localhost:8080" + nodeProperties.getBasePath() + removePath + "?object=" + object;
            HttpHeaders head = new HttpHeaders();
            head.set("Header-Name", "Header-Value");
            HttpEntity<String> entity = new HttpEntity<>(head);
            restTemplate.exchange(urlRem, HttpMethod.DELETE, entity, String.class);

            peerService.distributeAndRegister(transformed, object);

            long end = System.nanoTime();
            double durationMs = (end - start) / 1_000_000.0;
            double throughputMBps = (inputDataSize / 1024.0 / 1024.0) / (durationMs / 1000.0);

            if (benchmarkProperties.isEnabled()) {
                writeCsv(object, inputDataSize, durationMs, throughputMBps);
            }
        }

        private JSONArray fetchList(String getUrl) {
            HttpHeaders headers = new HttpHeaders();
            headers.set("Header-Name", "Header-Value");
            HttpEntity<String> entity = new HttpEntity<>(headers);
            ResponseEntity<String> response = restTemplate.exchange(getUrl, HttpMethod.GET, entity, String.class);
            return new JSONArray(response.getBody());
        }

        private void writeCsv(String object, int inputSize, double durationMs, double throughputMBps) {
            try {
                String line = System.nanoTime() + "," + object + "," + inputSize + ","
                        + String.format("%.2f", durationMs) + ","
                        + String.format("%.3f", throughputMBps) + ","
                        + Runtime.getRuntime().availableProcessors() + ","
                        + System.getProperty("os.arch") + ","
                        + System.getProperty("java.version") + "\n";
                Files.write(Paths.get(benchmarkProperties.getCsvFile()), line.getBytes(),
                        StandardOpenOption.CREATE, StandardOpenOption.APPEND);
            } catch (Exception ex) {
                if (benchmarkProperties.isDebug()) {
                    System.err.println("[node] Benchmark write failed: " + ex.getMessage());
                }
            }
        }
    }
}
