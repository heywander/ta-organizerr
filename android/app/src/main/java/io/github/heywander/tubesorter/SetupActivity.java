package io.github.heywander.tubesorter;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;

import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Asks for the server's address and checks that TubeSorter answers there. */
public class SetupActivity extends Activity {

    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());

    private EditText address;
    private Button connect;
    private TextView status;
    /** Counts checks, so the answer to an abandoned one is ignored. */
    private int attempt;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_setup);
        Insets.keepClear(findViewById(R.id.root));

        address = findViewById(R.id.address);
        connect = findViewById(R.id.connect);
        status = findViewById(R.id.status);
        Button cancel = findViewById(R.id.cancel);

        String current = Prefs.server(this);
        if (current != null) {
            if (savedInstanceState == null) {
                address.setText(current);
                address.setSelection(current.length());
            }
            cancel.setVisibility(View.VISIBLE);
            cancel.setOnClickListener(view -> finish());
        }

        connect.setOnClickListener(view -> check());
        address.setOnEditorActionListener((view, action, event) -> {
            if (action == EditorInfo.IME_ACTION_GO) {
                check();
                return true;
            }
            return false;
        });
    }

    @Override
    protected void onDestroy() {
        attempt++;
        worker.shutdownNow();
        super.onDestroy();
    }

    private void check() {
        final List<String> candidates;
        try {
            candidates = ServerAddress.candidates(address.getText().toString());
        } catch (ServerAddress.InvalidAddress error) {
            boolean empty = address.getText().toString().trim().isEmpty();
            showProblem(getString(empty ? R.string.setup_error_empty : R.string.setup_error_invalid));
            return;
        }

        final int mine = ++attempt;
        setBusy(true);
        status.setTextColor(getColor(R.color.text_muted));
        status.setText(getString(R.string.setup_checking, shown(candidates.get(candidates.size() - 1))));
        status.setVisibility(View.VISIBLE);

        worker.execute(() -> {
            // The first candidate that is TubeSorter wins. Otherwise report
            // the most telling failure: "refused" or "not TubeSorter" says
            // more than "nothing answered" from the other scheme.
            ServerCheck.Result best = null;
            for (String candidate : candidates) {
                ServerCheck.Result result = ServerCheck.probe(candidate);
                if (result.outcome == ServerCheck.Outcome.FOUND) {
                    best = result;
                    break;
                }
                if (best == null || rank(result.outcome) > rank(best.outcome)) {
                    best = result;
                }
            }
            final ServerCheck.Result answer = best;
            main.post(() -> {
                if (mine == attempt && !isFinishing() && !isDestroyed()) {
                    finishCheck(answer);
                }
            });
        });
    }

    private static int rank(ServerCheck.Outcome outcome) {
        switch (outcome) {
            case REFUSED:
                return 3;
            case NOT_TUBESORTER:
                return 2;
            case CERTIFICATE:
                return 1;
            default:
                return 0;
        }
    }

    private void finishCheck(ServerCheck.Result result) {
        setBusy(false);
        String where = shown(result.origin);
        switch (result.outcome) {
            case FOUND:
                Prefs.setServer(this, result.origin);
                Intent open = new Intent(this, MainActivity.class);
                open.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
                open.putExtra(MainActivity.EXTRA_SERVER_CHANGED, true);
                startActivity(open);
                finish();
                return;
            case REFUSED:
                showProblem(getString(R.string.setup_error_refused, where));
                return;
            case NOT_TUBESORTER:
                showProblem(getString(R.string.setup_error_not_tubesorter, where));
                return;
            case CERTIFICATE:
                showProblem(getString(R.string.setup_error_certificate, where));
                return;
            default:
                showProblem(getString(R.string.setup_error_unreachable, where));
        }
    }

    /** An origin without its scheme, for messages. */
    private static String shown(String origin) {
        return origin.replaceFirst("^https?://", "");
    }

    private void showProblem(String message) {
        status.setTextColor(getColor(R.color.danger));
        status.setText(message);
        status.setVisibility(View.VISIBLE);
    }

    private void setBusy(boolean busy) {
        connect.setEnabled(!busy);
        address.setEnabled(!busy);
    }
}
