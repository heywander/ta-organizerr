package io.github.heywander.tubesorter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import java.util.Arrays;

import org.junit.Test;

public class ServerAddressTest {

    @Test
    public void aBareAddressIsTriedSecurelyFirst() throws Exception {
        assertEquals(
                Arrays.asList("https://192.168.1.10:8002", "http://192.168.1.10:8002"),
                ServerAddress.candidates("  192.168.1.10:8002 "));
        assertEquals(
                Arrays.asList("https://tubesorter.lan", "http://tubesorter.lan"),
                ServerAddress.candidates("tubesorter.lan"));
    }

    @Test
    public void aNamedSchemeIsTheOnlyOneTried() throws Exception {
        assertEquals(
                Arrays.asList("http://192.168.1.10:8002"),
                ServerAddress.candidates("http://192.168.1.10:8002/"));
        assertEquals(
                Arrays.asList("https://sorter.example.org"),
                ServerAddress.candidates("HTTPS://Sorter.Example.org/health?x=1"));
    }

    @Test
    public void onlyTheOriginIsKept() throws Exception {
        assertEquals("http://nas:8002", ServerAddress.origin("http://NAS:8002/recovery?tab=jobs#x"));
        assertEquals("http://nas", ServerAddress.origin("http://nas:80/"));
        assertEquals("https://nas", ServerAddress.origin("https://nas:443"));
        assertEquals("https://nas:8443", ServerAddress.origin("https://nas:8443"));
        assertEquals("http://[fd00::1]:8002", ServerAddress.origin("http://[fd00::1]:8002/"));
    }

    @Test
    public void whatIsNotAWebAddressIsRefused() {
        for (String bad : new String[] {
                "", "   ", "ftp://nas", "file:///etc/passwd", "javascript://alert(1)",
                "http://", "http://user:secret@nas:8002", "http://nas:0", "http://nas:99999",
                "not an address", "http://na s",
        }) {
            assertThrows(bad, ServerAddress.InvalidAddress.class, () -> ServerAddress.candidates(bad));
        }
    }

    @Test
    public void pagesOfTheServerAreToldFromEverythingElse() {
        String origin = "http://192.168.1.10:8002";
        assertTrue(ServerAddress.sameOrigin(origin, "http://192.168.1.10:8002/health"));
        assertTrue(ServerAddress.sameOrigin(origin, "HTTP://192.168.1.10:8002"));
        assertTrue(ServerAddress.sameOrigin(origin, "http://192.168.1.10:8002/recovery?q=a|b c{d}"));
        assertFalse(ServerAddress.sameOrigin(origin, "http://evil.example\\@192.168.1.10:8002/"));
        assertFalse(ServerAddress.sameOrigin(origin, "https://192.168.1.10:8002/health"));
        assertFalse(ServerAddress.sameOrigin(origin, "http://192.168.1.10:8003/"));
        assertFalse(ServerAddress.sameOrigin(origin, "http://192.168.1.10.evil.example:8002/"));
        assertFalse(ServerAddress.sameOrigin(origin, "http://192.168.1.10:8002@evil.example/"));
        assertFalse(ServerAddress.sameOrigin(origin, "https://www.youtube.com/watch?v=x"));
        assertFalse(ServerAddress.sameOrigin(origin, "tubesorter-app://change-server"));
        assertFalse(ServerAddress.sameOrigin(origin, "about:blank"));
        assertFalse(ServerAddress.sameOrigin(origin, null));
    }
}
