// Consecutive vertices share a part. Every part has at most ceil(n / k) of them.
#include <bits/stdc++.h>
using namespace std;

int main() {
    int n, m, k;
    double eps;
    cin >> n >> m >> k >> eps;
    int size = (n + k - 1) / k;
    for (int v = 0; v < n; v++) printf("%d%c", v / size + 1, v + 1 < n ? ' ' : '\n');
}
