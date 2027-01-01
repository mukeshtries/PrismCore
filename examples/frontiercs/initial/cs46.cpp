// Giffler-Thompson schedule. A machine takes the waiting job with the most work left.
#include <bits/stdc++.h>
using namespace std;

int main() {
    int jobs, machines;
    cin >> jobs >> machines;
    vector<vector<pair<int, long long>>> route(jobs, vector<pair<int, long long>>(machines));
    for (auto& row : route)
        for (auto& [machine, time] : row) cin >> machine >> time;
    vector<int> next(jobs);
    vector<long long> ready(jobs), work(jobs), free(machines);
    for (int j = 0; j < jobs; j++)
        for (auto& [machine, time] : route[j]) work[j] += time;
    vector<vector<int>> order(machines);
    for (int left = jobs * machines; left--;) {
        auto start = [&](int j) { return max(ready[j], free[route[j][next[j]].first]); };
        int machine = -1, best = -1;
        long long finish = LLONG_MAX;
        for (int j = 0; j < jobs; j++) {
            if (next[j] == machines) continue;
            auto [m, time] = route[j][next[j]];
            if (start(j) + time < finish) finish = start(j) + time, machine = m;
        }
        for (int j = 0; j < jobs; j++) {
            if (next[j] == machines || route[j][next[j]].first != machine || start(j) >= finish) continue;
            if (best < 0 || work[j] > work[best]) best = j;
        }
        long long time = route[best][next[best]].second;
        ready[best] = free[machine] = start(best) + time;
        work[best] -= time;
        next[best]++;
        order[machine].push_back(best);
    }
    for (auto& row : order)
        for (int j = 0; j < jobs; j++) printf("%d%c", row[j], j + 1 < jobs ? ' ' : '\n');
}
