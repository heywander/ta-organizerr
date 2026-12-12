package io.github.heywander.tubesorter;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.cert.CertificateException;

import javax.net.ssl.SSLHandshakeException;
import javax.net.ssl.SSLPeerUnverifiedException;

import org.json.JSONException;
import org.json.JSONObject;

/** Asks an address whether it is a TubeSorter server. Runs off the main thread. */
final class ServerCheck {

    enum Outcome { FOUND, UNREACHABLE, NOT_TUBESORTER, REFUSED, CERTIFICATE }

    static final class Result {
        final Outcome outcome;
        /** The origin that answered; it differs from the one asked after a redirect to https. */
        final String origin;

        Result(Outcome outcome, String origin) {
            this.outcome = outcome;
            this.origin = origin;
        }
    }

    private static final int CONNECT_TIMEOUT_MS = 5000;
    private static final int READ_TIMEOUT_MS = 8000;
    private static final int MAX_BODY_BYTES = 64 * 1024;

    private ServerCheck() {
    }

    static Result probe(String origin) {
        return probe(origin, true);
    }

    private static Result probe(String origin, boolean followUpgrade) {
        HttpURLConnection connection = null;
        try {
            // TubeSorter answers this without a sign-in, and nothing else is
            // likely to answer it with the same field.
            connection = (HttpURLConnection) new URL(origin + "/api/auth/setup-status").openConnection();
            connection.setConnectTimeout(CONNECT_TIMEOUT_MS);
            connection.setReadTimeout(READ_TIMEOUT_MS);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestProperty("Accept", "application/json");
            int status = connection.getResponseCode();

            if (status >= 300 && status < 400 && followUpgrade) {
                // A proxy that sends http to https: follow it once, and only
                // to the same host.
                String location = connection.getHeaderField("Location");
                if (location != null && origin.startsWith("http://")) {
                    try {
                        URL asked = new URL(origin);
                        URL target = new URL(ServerAddress.origin(new URL(asked, location).toString()));
                        if (target.getProtocol().equals("https")
                                && target.getHost().equalsIgnoreCase(asked.getHost())) {
                            return probe(ServerAddress.origin(target.toString()), false);
                        }
                    } catch (ServerAddress.InvalidAddress | IOException ignored) {
                        // Fall through: whatever redirected is not TubeSorter.
                    }
                }
                return new Result(Outcome.NOT_TUBESORTER, origin);
            }
            if (status == 403) {
                return new Result(Outcome.REFUSED, origin);
            }
            if (status != 200) {
                return new Result(Outcome.NOT_TUBESORTER, origin);
            }
            try (InputStream body = connection.getInputStream()) {
                JSONObject answer = new JSONObject(readLimited(body));
                if (answer.opt("setup_required") instanceof Boolean) {
                    return new Result(Outcome.FOUND, origin);
                }
            } catch (JSONException error) {
                // Not JSON: some other web server.
            }
            return new Result(Outcome.NOT_TUBESORTER, origin);
        } catch (SSLHandshakeException | SSLPeerUnverifiedException error) {
            return new Result(certificateProblem(error) ? Outcome.CERTIFICATE : Outcome.UNREACHABLE, origin);
        } catch (IOException | RuntimeException error) {
            return new Result(Outcome.UNREACHABLE, origin);
        } finally {
            if (connection != null) {
                connection.disconnect();
            }
        }
    }

    /** A TLS failure caused by the certificate, as opposed to there being no TLS at all. */
    private static boolean certificateProblem(Throwable error) {
        for (Throwable cause = error; cause != null; cause = cause.getCause()) {
            if (cause instanceof CertificateException || cause instanceof SSLPeerUnverifiedException) {
                return true;
            }
        }
        return false;
    }

    private static String readLimited(InputStream body) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int read;
        while (out.size() < MAX_BODY_BYTES && (read = body.read(buffer)) != -1) {
            out.write(buffer, 0, Math.min(read, MAX_BODY_BYTES - out.size()));
        }
        return new String(out.toByteArray(), StandardCharsets.UTF_8);
    }
}
