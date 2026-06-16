package com.iot.system.node.service;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.DTO.RegisterDTO;
import com.iot.system.node.config.NodeProperties;
import com.iot.system.node.config.PeaontProperties;
import jakarta.annotation.PostConstruct;
import org.json.JSONArray;
import org.json.JSONObject;
import org.springframework.http.HttpEntity;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.http.ResponseEntity;
import org.springframework.stereotype.Service;
import org.springframework.web.client.RestTemplate;

import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.UUID;

/**
 * Topology-aware peer communication. The peer URL list comes from
 * {@link NodeProperties#getPeers()}, so a single binary can act as
 * nodo01/02/03/04 by changing env vars.
 *
 * Round-robin fallback: when k > peers.size() (e.g. testing k=6 on a 4-node
 * cluster) BlockDTOs are distributed cyclically across the available peers.
 * Distribution and collection use the same modulo so reconstruction stays
 * correct; the safety property does degrade (a single compromised node now
 * holds multiple fragments), so this should be flagged in any paper using
 * it. The mapping rule used is `peers[i % peers.size()]` for fragment i.
 */
@Service
public class PeerService {

    private final NodeProperties node;
    private final PeaontProperties peaont;
    private final RestTemplate restTemplate;

    public PeerService(NodeProperties node, PeaontProperties peaont, RestTemplate restTemplate) {
        this.node = node;
        this.peaont = peaont;
        this.restTemplate = restTemplate;
    }

    @PostConstruct
    void logTopology() {
        int k = peaont.getK();
        int e = peaont.getE();
        int f = peaont.getF();
        int p = node.getPeers().size();

        // Paper §4 hard requirements (the system would not produce correct
        // results if these are violated).
        if (k % 2 != 0) {
            System.err.printf(
                    "[PeerService] ERROR: k = %d is odd. The PE-AONT paper §4 requires k even " +
                    "for the AONT self-inverse property; reconstruction will not round-trip.%n",
                    k);
        }
        if (f != 2) {
            System.err.printf(
                    "[PeerService] ERROR: f = %d. This implementation requires f = 2 " +
                    "(BlockDTO[0] = [IV, result[0]] makes the matrix non-uniform for any " +
                    "other value). Set PEAONT_F=2.%n", f);
        }
        if (e >= k) {
            System.err.printf(
                    "[PeerService] WARN: e = %d >= k = %d. Paper §3.1 requires e < k; " +
                    "e = k is only meaningful as a full-encryption baseline.%n", e, k);
        }

        // Paper §4 soft recommendations.
        if (k < 4) {
            System.err.printf(
                    "[PeerService] WARN: k = %d < 4. Paper §4 sets k_min = 4 (the AONT input " +
                    "block count must be ≥ 4); results are produced but flagged.%n", k);
        }
        if (e < 3) {
            System.err.printf(
                    "[PeerService] INFO: e = %d < 3. Paper §4: key-exposure protection " +
                    "requires e >= 3; e = 2 is the 'lower protection' regime benchmarked " +
                    "in the paper.%n", e);
        }
        if (k > p) {
            System.out.printf(
                    "[PeerService] CYCLIC distribution: k=%d > peers=%d. " +
                    "Fragments will be round-robined across the %d available peers; " +
                    "some peers will hold more than one fragment per object.%n",
                    k, p, p);
        } else if (k < p) {
            System.out.printf(
                    "[PeerService] k=%d < peers=%d: only the first %d peer URLs will be used.%n",
                    k, p, k);
        }
        // Paper dispersal constraint (Bondaruk-Krzemien 2022, §5):
        //   if e == k-1:  max k-2 fragments per storage site
        //   if e <  k-1:  max 1 fragment per storage site
        int maxPerPeer = (k + p - 1) / p;   // ceil(k / p)
        int allowed = (e == k - 1) ? (k - 2) : 1;
        if (maxPerPeer > allowed && p > 0) {
            String caseStr = (e == k - 1) ? "e == k-1" : "e < k-1";
            System.err.printf(
                    "[PeerService] WARN: PE-AONT paper dispersal violated. " +
                    "With %s (k=%d, e=%d) the paper allows at most %d fragment(s) " +
                    "per storage site, but round-robin on %d peers yields " +
                    "ceil(%d/%d) = %d. The system continues to work (reconstruction " +
                    "round-trips), but the paper's security guarantee no longer holds.%n",
                    caseStr, k, e, allowed, p, k, p, maxPerPeer);
        }
    }

    public List<String> getPeers() {
        return node.getPeers();
    }

    /**
     * POSTs each row of `transformed` to the matching peer at peers[i]/block/adding
     * and then registers the resulting fragment IDs in the central register.
     * When k > peers.size() peers are reused round-robin.
     */
    public void distributeAndRegister(BlockDTO[] transformed, String object) {
        List<String> ids = new ArrayList<>(transformed.length);
        List<String> peers = node.getPeers();
        int p = peers.size();
        for (int x = 0; x < transformed.length; x++) {
            String url = peers.get(x % p) + "/block/adding";
            String id = restTemplate.postForObject(url, transformed[x], String.class);
            ids.add(id);
        }
        RegisterDTO registerDTO = new RegisterDTO();
        registerDTO.setId(String.valueOf(UUID.randomUUID()));
        registerDTO.setObject(object);
        registerDTO.setIds(ids);
        restTemplate.postForObject(node.getRegisterUrl() + "/adding", registerDTO, void.class);
    }

    /**
     * Looks up `object` in the register, then fetches each fragment from its
     * owning peer. Uses the same `peers[i % peers.size()]` rule as the
     * distribution path, so round-robined fragments are read back from the
     * same peer that stored them.
     */
    public BlockDTO[] collectBlocks(String object) {
        RegisterDTO registerDTO = lookupRegister(object);
        List<String> peers = node.getPeers();
        int p = peers.size();
        BlockDTO[] blockDTOS = new BlockDTO[registerDTO.getIds().size()];
        for (int i = 0; i < registerDTO.getIds().size(); i++) {
            String url = peers.get(i % p) + "/block/id?id=" + registerDTO.getIds().get(i);
            HttpHeaders headers = new HttpHeaders();
            headers.set("Header-Name", "Header-Value");
            HttpEntity<String> entity = new HttpEntity<>(headers);
            ResponseEntity<String> responseEntity = restTemplate.exchange(url, HttpMethod.GET, entity, String.class);
            JSONObject jsonObject = new JSONObject(responseEntity.getBody());
            blockDTOS[i] = parseBlock(jsonObject);
        }
        return blockDTOS;
    }

    public RegisterDTO lookupRegister(String object) {
        String url = node.getRegisterUrl() + "/object?object=" + object;
        HttpHeaders headers = new HttpHeaders();
        headers.set("Header-Name", "Header-Value");
        HttpEntity<String> entity = new HttpEntity<>(headers);
        ResponseEntity<String> responseEntity = restTemplate.exchange(url, HttpMethod.GET, entity, String.class);
        JSONObject jsonObject = new JSONObject(responseEntity.getBody());
        RegisterDTO registerDTO = new RegisterDTO();
        registerDTO.setId(jsonObject.getString("id"));
        registerDTO.setObject(jsonObject.getString("object"));
        JSONArray array = jsonObject.getJSONArray("ids");
        List<String> newIds = new ArrayList<>(array.length());
        for (int p = 0; p < array.length(); p++) {
            newIds.add(array.getString(p));
        }
        registerDTO.setIds(newIds);
        return registerDTO;
    }

    private static BlockDTO parseBlock(JSONObject jsonObject) {
        BlockDTO blockDTO = new BlockDTO();
        blockDTO.setId(jsonObject.getString("id"));
        blockDTO.setF(jsonObject.getInt("f"));
        JSONArray array = jsonObject.getJSONArray("block");
        ArrayList<byte[]> blocks = new ArrayList<>(array.length());
        for (int p = 0; p < array.length(); p++) {
            blocks.add(Base64.getDecoder().decode(array.getString(p)));
        }
        blockDTO.setBlock(blocks);
        return blockDTO;
    }
}
