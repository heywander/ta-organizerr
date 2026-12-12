package io.github.heywander.tubesorter;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/**
 * Turns what someone typed into the address of a TubeSorter server.
 *
 * <p>TubeSorter is always served from the root of its address, so the app
 * keeps only the origin: scheme, host and port.
 */
final class ServerAddress {

    private ServerAddress() {
    }

    /** Thrown when the text cannot be an http or https address. */
    static final class InvalidAddress extends Exception {
        InvalidAddress(String message) {
            super(message);
        }
    }

    /**
     * The origins worth trying for the typed text, best first.
     *
     * <p>Text that names its scheme yields exactly that origin. Text without
     * one ("192.168.1.10:8002") yields https first and then http, so a server
     * that offers both is reached over the encrypted one.
     */
    static List<String> candidates(String typed) throws InvalidAddress {
        String text = typed == null ? "" : typed.trim();
        if (text.isEmpty()) {
            throw new InvalidAddress("empty");
        }
        List<String> found = new ArrayList<>();
        if (text.matches("^[A-Za-z][A-Za-z0-9+.-]*://.*")) {
            found.add(origin(text));
        } else {
            found.add(origin("https://" + text));
            found.add(origin("http://" + text));
        }
        return found;
    }

    /** The scheme, host and port of an http or https address, in one fixed spelling. */
    static String origin(String address) throws InvalidAddress {
        URI uri;
        try {
            uri = new URI(withoutPath(address.trim()));
        } catch (URISyntaxException | NullPointerException error) {
            throw new InvalidAddress("not an address");
        }
        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
        if (!scheme.equals("http") && !scheme.equals("https")) {
            throw new InvalidAddress("not http or https");
        }
        String host = uri.getHost();
        if (host == null || host.isEmpty()) {
            throw new InvalidAddress("no host");
        }
        if (uri.getRawUserInfo() != null) {
            // A password in an address would be stored and shown in plain text.
            throw new InvalidAddress("user name in address");
        }
        int port = uri.getPort();
        boolean standard = port == -1
                || (scheme.equals("http") && port == 80)
                || (scheme.equals("https") && port == 443);
        if (!standard && (port < 1 || port > 65535)) {
            throw new InvalidAddress("port out of range");
        }
        return scheme + "://" + host.toLowerCase(Locale.ROOT) + (standard ? "" : ":" + port);
    }

    /**
     * Cuts an address back to "scheme://authority". Paths and queries of real
     * pages hold characters the strict parser rejects, and none of it matters
     * for telling which server an address belongs to.
     */
    private static String withoutPath(String address) {
        int start = address.indexOf("://");
        if (start < 0) {
            return address;
        }
        int end = address.length();
        for (int i = start + 3; i < address.length(); i++) {
            char c = address.charAt(i);
            if (c == '/' || c == '?' || c == '#' || c == '\\') {
                end = i;
                break;
            }
        }
        return address.substring(0, end);
    }

    /** Whether an address belongs to the server at {@code origin}. */
    static boolean sameOrigin(String origin, String address) {
        if (origin == null || address == null) {
            return false;
        }
        try {
            return origin(address).equals(origin);
        } catch (InvalidAddress error) {
            return false;
        }
    }
}
