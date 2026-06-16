package com.iot.system.node.service;

import com.iot.system.node.DTO.BlockDTO;
import com.iot.system.node.config.BenchmarkProperties;
import com.iot.system.node.config.PeaontProperties;
import org.junit.jupiter.api.Test;

import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Equivalence guard: ensures that fragmentation + AONT + reverse-AONT +
 * fragmentation(reverse) round-trips back to the original payload (up to the
 * trailing zero-padding the algorithm introduces). The original codebase had
 * no such test, so adding/removing metrics or rearranging the pipeline in the
 * future could silently break correctness; this test catches it at build time.
 *
 * Note: the XOR-based AONTapplication is only self-inverse when k is even
 * (each block's `sum` term XORs out k times). k=4 (the default) is even, so
 * the round-trip works. Tests pin k=4.
 */
class DataServiceRoundTripTest {

    private static DataService newService(int l, int f, int k, int e) {
        PeaontProperties p = new PeaontProperties();
        p.setL(l);
        p.setF(f);
        p.setK(k);
        p.setE(e);
        BenchmarkProperties b = new BenchmarkProperties();
        return new DataService(p, b);
    }

    @Test
    void roundTrip_defaultParams_smallJsonBody() throws Exception {
        String body = "{\"id\":\"01\",\"object\":\"smoke\",\"body\":\"Hello PE-AONT, a small JSON payload\"}";
        assertRoundTrip(body, 7, 2, 4, 2);
    }

    @Test
    void roundTrip_e3_smallBody() throws Exception {
        String body = "{\"id\":\"02\",\"object\":\"smoke-e3\",\"body\":\"Three encrypted nodes baseline test payload\"}";
        assertRoundTrip(body, 7, 2, 4, 3);
    }

    @Test
    void roundTrip_largeRandomAlphanumericBody_e2() throws Exception {
        assertRoundTrip(randomAlphanumeric(100 * 1024), 7, 2, 4, 2);
    }

    @Test
    void roundTrip_largeRandomAlphanumericBody_e3() throws Exception {
        assertRoundTrip(randomAlphanumeric(100 * 1024), 7, 2, 4, 3);
    }

    @Test
    void breakdown_returnsAllFourPhases_andTotal() throws Exception {
        DataService svc = newService(7, 2, 4, 2);
        Map<String, Object> out = svc.fragmentationWithBreakdown(
                "{\"id\":\"03\",\"object\":\"breakdown\",\"body\":\"phase timing probe\"}", 2, 4, 2);

        assertTrue((double) out.get("phase1_split_ms") >= 0.0);
        assertTrue((double) out.get("phase2_aes_ms") >= 0.0);
        assertTrue((double) out.get("phase3_assembly_ms") >= 0.0);
        assertTrue((double) out.get("phase4_aont_ms") >= 0.0);
        assertTrue((double) out.get("core_total_ms") > 0.0);
        assertNotNull(out.get("transformed"));
        assertTrue((Integer) out.get("inputSizeBytes") > 0);
    }

    @Test
    void fragmentationProducesKBlocksWithFFragmentsEach() throws Exception {
        DataService svc = newService(7, 2, 4, 2);
        String body = "{\"id\":\"04\",\"object\":\"shape\",\"body\":\"matrix shape verification\"}";
        BlockDTO[] encrypted = (BlockDTO[]) svc.fragmentation(body, 2, 4, 2);

        assertEquals(4, encrypted.length, "expected k=4 BlockDTOs");
        for (BlockDTO b : encrypted) {
            assertNotNull(b);
            assertNotNull(b.getBlock());
            assertEquals(2, b.getBlock().size(), "expected f=2 fragments per BlockDTO");
        }
    }

    @Test
    void roundTrip_largerL_than_minimum_throws() {
        // The paper requires (m+1) mod k == 0, which in our naming is
        // l_required = (k-1)*f + 1 (for f=2). The loop in fragmentation()
        // assumes result.size() exactly matches this; a strictly larger l
        // re-enters the outer loop and dereferences past result.size().
        // This test documents the limitation: passing l larger than the
        // exact value triggers IndexOutOfBoundsException.
        DataService svc = newService(/*l=*/ 8, /*f=*/ 2, /*k=*/ 4, /*e=*/ 2);
        String body = "test body that fills 8 fragments beyond k*f-1=7";
        assertThrows(IndexOutOfBoundsException.class,
                () -> svc.fragmentation(body, 2, 4, 2));
    }

    @Test
    void roundTrip_f3_breaks_matrix_uniformity() {
        // BlockDTO[0] holds [IV, result[0]] regardless of f, so for f != 2
        // the matrix is non-uniform (row 0 has 2 cells, the others have f).
        // The AONT XOR pass in turn requires sum.length == temp.length on
        // every row, which fails for f != 2. This test documents the
        // limitation: the paper layout in Figure 2 fixes #f = 2 for the
        // benchmarks, and so does this implementation.
        DataService svc = newService(/*l=*/ 10, /*f=*/ 3, /*k=*/ 4, /*e=*/ 2);
        String body = "test body for f=3 (non-uniform matrix expected to break)";
        // We assert *any* exception escapes — the precise type depends on
        // where the inconsistency surfaces (IndexOutOfBoundsException in the
        // assignment loop, IllegalStateException from the AONT uniformity
        // guard, or NPE on missing cells). The point is that f != 2 is
        // unsupported, not the exact stack trace.
        assertThrows(Exception.class,
                () -> {
                    Object frag = svc.fragmentation(body, 3, 4, 2);
                    if (frag instanceof BlockDTO[] m) {
                        svc.AONTapplication(m, 3, 4);
                    }
                });
    }

    @Test
    void aontIsSelfInverse_whenKIsEven() throws Exception {
        DataService svc = newService(7, 2, 4, 2);
        String body = "{\"id\":\"05\",\"object\":\"selfinverse\",\"body\":\"AONT self-inverse property test\"}";
        BlockDTO[] encrypted = (BlockDTO[]) svc.fragmentation(body, 2, 4, 2);
        BlockDTO[] transformed = svc.AONTapplication(encrypted, 2, 4);
        BlockDTO[] reversed = svc.AONTapplication(transformed, 2, 4);

        for (int i = 0; i < encrypted.length; i++) {
            assertEquals(encrypted[i].getBlock().size(), reversed[i].getBlock().size(),
                    "fragment count mismatch at i=" + i);
            for (int j = 0; j < encrypted[i].getBlock().size(); j++) {
                assertArrayEquals(encrypted[i].getBlock().get(j),
                        reversed[i].getBlock().get(j),
                        "Round-tripped AONT differs at BlockDTO[" + i + "].block[" + j + "]");
            }
        }
    }

    // ---------- helpers ----------

    /**
     * Full forward+reverse round-trip:
     *   body → fragmentation → AONT → AONT (reverse) → fragmentation (reverse) → bytes
     * Asserts that the first `body.length` bytes of the recovered output match
     * the original UTF-8 bytes. PE-AONT pads the final fragment so trailing
     * zero bytes are expected and ignored.
     */
    private static void assertRoundTrip(String body, int l, int f, int k, int e) throws Exception {
        DataService svc = newService(l, f, k, e);

        Object frag = svc.fragmentation(body, f, k, e);
        assertInstanceOf(BlockDTO[].class, frag);
        BlockDTO[] encrypted = (BlockDTO[]) frag;
        assertEquals(k, encrypted.length);

        BlockDTO[] transformed = svc.AONTapplication(encrypted, f, k);
        BlockDTO[] reversed = svc.AONTapplication(transformed, f, k);

        Object recoveredObj = svc.fragmentation(reversed, f, k, e);
        assertInstanceOf(byte[].class, recoveredObj);
        byte[] recovered = (byte[]) recoveredObj;

        byte[] expected = body.getBytes(StandardCharsets.UTF_8);
        assertTrue(recovered.length >= expected.length,
                () -> "recovered shorter than original: " + recovered.length + " < " + expected.length);
        for (int i = 0; i < expected.length; i++) {
            int idx = i;
            assertEquals(expected[i], recovered[i],
                    () -> "byte mismatch at index " + idx + " (l=" + l + " f=" + f + " k=" + k + " e=" + e + ")");
        }
        // Trailing bytes (if any) must be zero-padding.
        for (int i = expected.length; i < recovered.length; i++) {
            int idx = i;
            assertEquals((byte) 0, recovered[i],
                    () -> "non-zero trailing byte at index " + idx);
        }
    }

    private static String randomAlphanumeric(int length) {
        SecureRandom rng = new SecureRandom();
        char[] buf = new char[length];
        for (int i = 0; i < length; i++) {
            int v = rng.nextInt(62);
            if (v < 26) buf[i] = (char) ('A' + v);
            else if (v < 52) buf[i] = (char) ('a' + (v - 26));
            else buf[i] = (char) ('0' + (v - 52));
        }
        return new String(buf);
    }
}
