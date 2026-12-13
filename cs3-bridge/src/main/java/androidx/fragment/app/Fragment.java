package androidx.fragment.app;

import android.content.Context;
import android.os.Bundle;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;

public class Fragment {
    private Bundle arguments;

    public Bundle getArguments() { return arguments; }
    public void setArguments(Bundle args) { this.arguments = args; }
    public Context getContext() { return null; }
    public FragmentActivity getActivity() { return null; }
    public View onCreateView(LayoutInflater inflater, ViewGroup container, Bundle savedInstanceState) { return null; }
    public void onViewCreated(View view, Bundle savedInstanceState) {}
}
