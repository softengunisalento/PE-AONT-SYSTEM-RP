package com.iot.system.node.service;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.config.BenchmarkProperties;
import com.iot.system.node.config.PeaontProperties;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import javax.crypto.Cipher;
import javax.crypto.SecretKey;
import javax.crypto.spec.IvParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;

/**
 * Core PE-AONT logic. Algorithm parameters (l, f, k, e) and the AES key/IV are
 * injected from {@link PeaontProperties} at startup so they can be reconfigured
 * via env vars without rebuilding the JAR. The fragmentation+AONT routines are
 * unchanged from the original implementation -- only the parameter source moved
 * from `public static final` constants to instance fields.
 */
@Service
public class DataService {

    private final int l;
    private final int f;
    private final int k;
    private final int e;
    private final SecretKey secretKey;
    private final byte[] iv;
    private final IvParameterSpec ivParameterSpec;
    private final boolean debug;

    @Autowired
    public DataService(PeaontProperties peaont, BenchmarkProperties benchmark) {
        this.l = peaont.getL();
        this.f = peaont.getF();
        this.k = peaont.getK();
        this.e = peaont.getE();
        this.secretKey = new SecretKeySpec(peaont.getAesKey().getBytes(StandardCharsets.UTF_8), "AES");
        this.iv = peaont.getIv().getBytes(StandardCharsets.UTF_8);
        this.ivParameterSpec = new IvParameterSpec(this.iv);
        this.debug = benchmark.isDebug();
    }

    public int getL() { return l; }
    public int getF() { return f; }
    public int getK() { return k; }
    public int getE() { return e; }
    public SecretKey getSecretKey() { return secretKey; }
    public IvParameterSpec getIvParameterSpec() { return ivParameterSpec; }
    public byte[] getIv() { return iv; }

    private void debugPrint(String message) {
        if (debug) {
            System.out.println(message);
        }
    }

    /**
     * Two-way PE-AONT entry point.
     * - If `object` is a String body: produces BlockDTO[] (encrypted + AONT'd matrix).
     * - If `object` is a BlockDTO[]: reconstructs the original byte[] payload.
     * Algorithm parameters f/k/e are passed explicitly so the benchmark endpoints
     * can call with synthetic values (e.g. e=k for the full-encryption baseline).
     */
    public Object fragmentation(Object object, int f, int k, int e) throws Exception {

        if (object instanceof String body) {
            byte[] jsonReq = body.getBytes(StandardCharsets.UTF_8);
            int estimatedFragments = Math.max(l, 16);
            ArrayList<byte[]> fragments = new ArrayList<>(estimatedFragments);
            ArrayList<byte[]> frags = new ArrayList<>(estimatedFragments);
            ArrayList<byte[]> final_frags = new ArrayList<>(estimatedFragments);
            ArrayList<byte[]> frammenti_uno = new ArrayList<>(estimatedFragments);
            ArrayList<byte[]> frammenti_due = new ArrayList<>(estimatedFragments);
            ArrayList<byte[]> result;
            int total = jsonReq.length;
            int partSize = (int) Math.ceil((double) total / l);
            debugPrint("partsize " + partSize);

            fragments = createFrag(partSize, total, fragments, jsonReq, l);

            int to_cyp = (e * f) - 1;
            frags = cypherFrag(to_cyp, fragments, frags);

            for (int i = to_cyp; i < fragments.size(); i++) {
                final_frags.add(fragments.get(i));
                debugPrint("Testo rimasto [" + fragments.get(i).length + " bytes]");
            }

            int length_one = max_length(frags);
            int length_two = max_length(final_frags);
            int length = Math.max(length_one, length_two);

            frammenti_uno = add_padd(frags, frammenti_uno, length);
            frammenti_due = add_padd(final_frags, frammenti_due, length);

            result = concatenate(frammenti_uno, frammenti_due);

            BlockDTO[] blockDTOS = new BlockDTO[k];
            for (int idx = 0; idx < k; idx++) {
                blockDTOS[idx] = new BlockDTO();
                blockDTOS[idx].setF(f);
                blockDTOS[idx].setId(String.valueOf(UUID.randomUUID()));
            }

            ArrayList<byte[]> blocchi = new ArrayList<>(f + 1);
            byte[] paddedIV = Arrays.copyOf(iv, length);
            blocchi.add(paddedIV);
            blocchi.add(result.get(0));
            blockDTOS[0].setBlock(blocchi);

            for (int j = 1; j < result.size(); ) {
                for (int i = 1; i < k; ) {
                    ArrayList<byte[]> blocks = new ArrayList<>(f);
                    for (int g = 0; g < f; g++) {
                        blocks.add(result.get(j));
                        j++;
                    }
                    blockDTOS[i].setBlock(blocks);
                    i++;
                }
            }

            return blockDTOS;
        } else if (object instanceof BlockDTO[] originals) {
            ArrayList<byte[]> decripted = new ArrayList<>();
            ArrayList<byte[]> last = new ArrayList<>();
            for (int i = 0; i < k; i++) {
                if (i < e) {
                    ArrayList<byte[]> decifrati = new ArrayList<>();
                    if (i == 0) {
                        ArrayList<byte[]> temp = new ArrayList<>();
                        temp.add(originals[i].getBlock().get(1));
                        decifrati = decryptFrag(1, temp, decifrati);
                    } else {
                        decifrati = decryptFrag(f, originals[i].getBlock(), decifrati);
                    }
                    decripted.addAll(decifrati);
                } else {
                    ArrayList<byte[]> last_frags = new ArrayList<>();
                    for (int j = 0; j < originals[i].getBlock().size(); j++) {
                        last_frags.add(originals[i].getBlock().get(j));
                    }
                    last.addAll(last_frags);
                }
            }

            int lunghezza = decripted.get(0).length;
            ArrayList<byte[]> no_pad = new ArrayList<>();
            no_pad = remove_padd(last, lunghezza, no_pad);

            ArrayList<byte[]> text_original = concatenate(decripted, no_pad);
            for (byte[] frammento : text_original) {
                debugPrint("Frammento [" + frammento.length + " bytes]");
            }

            return make_req(text_original);
        }
        return new Object();
    }

    public static ArrayList<byte[]> createFrag(int partSize, int total, ArrayList<byte[]> fragments, byte[] jsonReq, int l) {
        int start = 0;
        for (int i = 0; i < l; i++) {
            if (start >= total) {
                break;
            }
            int actualSize = Math.min(partSize, total - start);
            byte[] part = new byte[actualSize];
            System.arraycopy(jsonReq, start, part, 0, actualSize);
            fragments.add(part);
            start += partSize;
        }
        return fragments;
    }

    public ArrayList<byte[]> cypherFrag(int to_cyp, ArrayList<byte[]> fragments, ArrayList<byte[]> frags) throws Exception {
        for (int i = 0; i < to_cyp; i++) {
            byte[] ciphertext = encrypt(fragments.get(i), secretKey, ivParameterSpec);
            frags.add(ciphertext);
            debugPrint("Testo cifrato [" + ciphertext.length + " bytes]");
        }
        return frags;
    }

    public ArrayList<byte[]> decryptFrag(int to_cyp, ArrayList<byte[]> fragments, ArrayList<byte[]> frags) throws Exception {
        for (int i = 0; i < to_cyp; i++) {
            byte[] decrypted = decrypt(fragments.get(i), secretKey, ivParameterSpec);
            frags.add(decrypted);
            debugPrint("Testo decifrato [" + decrypted.length + " bytes]");
        }
        return frags;
    }

    public static int max_length(ArrayList<byte[]> list) {
        int maxLength = 0;
        for (byte[] array : list) {
            if (array != null && array.length > maxLength) {
                maxLength = array.length;
            }
        }
        return maxLength;
    }

    public static ArrayList<byte[]> add_padd(ArrayList<byte[]> list, ArrayList<byte[]> frammenti, int length) {
        for (byte[] frag : list) {
            if (frag.length < length) {
                byte[] frammento = new byte[length];
                System.arraycopy(frag, 0, frammento, 0, frag.length);
                frammenti.add(frammento);
            } else {
                frammenti.add(frag);
            }
        }
        return frammenti;
    }

    public static ArrayList<byte[]> remove_padd(ArrayList<byte[]> last, int lunghezza, ArrayList<byte[]> no_pad) {
        for (byte[] array : last) {
            byte[] temp = new byte[lunghezza];
            System.arraycopy(array, 0, temp, 0, lunghezza);
            no_pad.add(temp);
        }
        return no_pad;
    }

    public static ArrayList<byte[]> concatenate(ArrayList<byte[]> list1, ArrayList<byte[]> list2) {
        ArrayList<byte[]> result = new ArrayList<>(list1.size() + list2.size());
        result.addAll(list1);
        result.addAll(list2);
        return result;
    }

    public static byte[] make_req(ArrayList<byte[]> text_original) {
        int totalLength = 0;
        for (byte[] arr : text_original) {
            totalLength += arr.length;
        }
        byte[] risultato = new byte[totalLength];
        int currentPos = 0;
        for (byte[] arr : text_original) {
            System.arraycopy(arr, 0, risultato, currentPos, arr.length);
            currentPos += arr.length;
        }
        return risultato;
    }

    /**
     * Thread-local Cipher instances. The previous implementation called
     * {@code Cipher.getInstance("AES/CBC/PKCS5Padding")} once per fragment,
     * which forces a fresh SunJCE provider service-resolution every time and
     * dominates the measured AES cost on small fragments. Caching the Cipher
     * per thread eliminates the provider lookup; we still call
     * {@code cipher.init(...)} on every operation, which is the supported
     * re-use pattern for {@link javax.crypto.Cipher} (it is not thread-safe
     * across threads but is reusable within a single thread).
     */
    private static final ThreadLocal<Cipher> ENCRYPT_CIPHER = ThreadLocal.withInitial(() -> {
        try {
            return Cipher.getInstance("AES/CBC/PKCS5Padding");
        } catch (Exception ex) {
            throw new IllegalStateException("Failed to acquire AES Cipher for encryption", ex);
        }
    });

    private static final ThreadLocal<Cipher> DECRYPT_CIPHER = ThreadLocal.withInitial(() -> {
        try {
            return Cipher.getInstance("AES/CBC/PKCS5Padding");
        } catch (Exception ex) {
            throw new IllegalStateException("Failed to acquire AES Cipher for decryption", ex);
        }
    });

    public static byte[] encrypt(byte[] plaintext, SecretKey secretKey, IvParameterSpec ivParams) throws Exception {
        Cipher cipher = ENCRYPT_CIPHER.get();
        cipher.init(Cipher.ENCRYPT_MODE, secretKey, ivParams);
        return cipher.doFinal(plaintext);
    }

    public static byte[] decrypt(byte[] ciphertext, SecretKey secretKey, IvParameterSpec ivParams) throws Exception {
        Cipher cipher = DECRYPT_CIPHER.get();
        cipher.init(Cipher.DECRYPT_MODE, secretKey, ivParams);
        return cipher.doFinal(ciphertext);
    }

    public BlockDTO[] AONTapplication(BlockDTO[] original, int f, int k) throws IndexOutOfBoundsException {
        BlockDTO[] transformed = new BlockDTO[k];
        for (int i = 0; i < k; i++) {
            transformed[i] = new BlockDTO();
            transformed[i].setId(original[i].getId());
            transformed[i].setF(original[i].getF());
            transformed[i].setBlock(new ArrayList<>());
        }

        for (int j = 0; j < f; j++) {
            byte[] sum = new byte[0];

            int i = 0;
            while (i < k) {
                byte[] temp = original[i].getBlock().get(j);
                if (sum.length == 0) {
                    sum = new byte[temp.length];
                    System.arraycopy(temp, 0, sum, 0, temp.length);
                } else {
                    for (int b = 0; b < Math.min(sum.length, temp.length); b++) {
                        sum[b] ^= temp[b];
                    }
                }
                i++;
            }

            i = 0;
            while (i < k) {
                byte[] temp = original[i].getBlock().get(j);
                if (sum.length != temp.length) {
                    throw new IllegalStateException("Matrix not uniform! sum.length=" + sum.length
                            + " != temp.length=" + temp.length
                            + " (violates PE-AONT paper requirement for f×k uniform matrix)");
                }
                byte[] result = new byte[temp.length];
                for (int b = 0; b < temp.length; b++) {
                    result[b] = (byte) (sum[b] ^ temp[b]);
                }
                transformed[i].getBlock().add(result);
                i++;
            }
        }
        return transformed;
    }

    /**
     * Builds the f×k BlockDTO matrix from the flat padded-fragment list. Slot
     * [0,0] holds the padded IV; the remaining cells fill row-major. Shared
     * between fragmentation() and fragmentationWithBreakdown() so the timing
     * pass and the production pass produce byte-identical output.
     */
    public BlockDTO[] assembleMatrix(ArrayList<byte[]> result, int length, int f, int k) {
        BlockDTO[] blockDTOS = new BlockDTO[k];
        for (int idx = 0; idx < k; idx++) {
            blockDTOS[idx] = new BlockDTO();
            blockDTOS[idx].setF(f);
            blockDTOS[idx].setId(String.valueOf(UUID.randomUUID()));
        }
        ArrayList<byte[]> blocchi = new ArrayList<>(f + 1);
        byte[] paddedIV = Arrays.copyOf(iv, length);
        blocchi.add(paddedIV);
        blocchi.add(result.get(0));
        blockDTOS[0].setBlock(blocchi);
        for (int j = 1; j < result.size(); ) {
            for (int i = 1; i < k; ) {
                ArrayList<byte[]> blocks = new ArrayList<>(f);
                for (int g = 0; g < f; g++) {
                    blocks.add(result.get(j));
                    j++;
                }
                blockDTOS[i].setBlock(blocks);
                i++;
            }
        }
        return blockDTOS;
    }

    /**
     * Per-phase instrumented fragmentation, for the Core-mode component breakdown
     * experiment. Functionally identical to fragmentation()+AONTapplication; the
     * only difference is per-phase System.nanoTime() probes that get returned in
     * the result map. Times are in milliseconds (double).
     */
    public Map<String, Object> fragmentationWithBreakdown(String body, int f, int k, int e) throws Exception {
        Map<String, Object> out = new HashMap<>();

        byte[] jsonReq = body.getBytes(StandardCharsets.UTF_8);
        int total = jsonReq.length;
        int partSize = (int) Math.ceil((double) total / l);

        long p1_s = System.nanoTime();
        ArrayList<byte[]> fragments = createFrag(partSize, total, new ArrayList<>(), jsonReq, l);
        long p1_e = System.nanoTime();

        long p2_s = System.nanoTime();
        int to_cyp = (e * f) - 1;
        ArrayList<byte[]> frags = cypherFrag(to_cyp, fragments, new ArrayList<>());
        ArrayList<byte[]> final_frags = new ArrayList<>();
        for (int i = to_cyp; i < fragments.size(); i++) {
            final_frags.add(fragments.get(i));
        }
        long p2_e = System.nanoTime();

        long p3_s = System.nanoTime();
        int length = Math.max(max_length(frags), max_length(final_frags));
        ArrayList<byte[]> frammenti_uno = add_padd(frags, new ArrayList<>(), length);
        ArrayList<byte[]> frammenti_due = add_padd(final_frags, new ArrayList<>(), length);
        ArrayList<byte[]> result = concatenate(frammenti_uno, frammenti_due);
        BlockDTO[] original = assembleMatrix(result, length, f, k);
        long p3_e = System.nanoTime();

        long p4_s = System.nanoTime();
        BlockDTO[] transformed = AONTapplication(original, f, k);
        long p4_e = System.nanoTime();

        double p1 = (p1_e - p1_s) / 1_000_000.0;
        double p2 = (p2_e - p2_s) / 1_000_000.0;
        double p3 = (p3_e - p3_s) / 1_000_000.0;
        double p4 = (p4_e - p4_s) / 1_000_000.0;

        out.put("phase1_split_ms", p1);
        out.put("phase2_aes_ms", p2);
        out.put("phase3_assembly_ms", p3);
        out.put("phase4_aont_ms", p4);
        out.put("core_total_ms", p1 + p2 + p3 + p4);
        out.put("inputSizeBytes", total);
        out.put("transformed", transformed);
        return out;
    }
}
