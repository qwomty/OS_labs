#include <algorithm>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <openssl/evp.h>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <vector>

using namespace std;
namespace fs = filesystem;

string sha1_file(const fs::path& path) {
    ifstream file(path, ios::binary);
    if (!file) return "";

    EVP_MD_CTX* ctx = EVP_MD_CTX_new();
    if (!ctx) return "";

    bool ok = (EVP_DigestInit_ex(ctx, EVP_sha1(), nullptr) == 1);
    char buf[65536];
    while (ok && (file.read(buf, sizeof(buf)) || file.gcount() > 0)) {
        ok = (EVP_DigestUpdate(ctx, buf, static_cast<size_t>(file.gcount())) == 1);
    }

    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int len = 0;
    ok = ok && !file.bad() && (EVP_DigestFinal_ex(ctx, digest, &len) == 1);
    EVP_MD_CTX_free(ctx);
    if (!ok) return "";

    static const char hex[] = "0123456789abcdef";
    string out(len * 2, '\0');
    for (unsigned int i = 0; i < len; ++i) {
        out[2 * i]     = hex[digest[i] >> 4];
        out[2 * i + 1] = hex[digest[i] & 0x0F];
    }
    return out;
}

bool replace_with_hardlink(const fs::path& target, const fs::path& dup) {
    static unsigned long n = 0;
    error_code ec;
    fs::path tmp;

    do {
        tmp = dup.parent_path() /
              (".dedup_tmp_" + to_string(getpid()) + "_" + to_string(n++));
        ec.clear();
        fs::create_hard_link(target, tmp, ec);
    } while (ec == errc::file_exists);

    if (ec) {
        cerr << "[ERR] link " << dup << ": " << ec.message() << '\n';
        return false;
    }

    fs::rename(tmp, dup, ec);
    if (ec) {
        cerr << "[ERR] rename " << dup << ": " << ec.message() << '\n';
        error_code rm_ec;
        fs::remove(tmp, rm_ec);
        return false;
    }
    return true;
}

int main(int argc, char* argv[]) {
    error_code ec;
    if (argc != 2 || !fs::is_directory(argv[1], ec)) {
        cerr << "Использование: " << argv[0] << " <каталог>\n";
        return 1;
    }

    int linked = 0, skipped = 0, errors = 0;

    vector<fs::path> files;
    fs::recursive_directory_iterator it(
        argv[1], fs::directory_options::skip_permission_denied, ec);
    if (ec) {
        cerr << "Ошибка открытия каталога: " << ec.message() << '\n';
        return 1;
    }

    for (fs::recursive_directory_iterator end; it != end; ) {
        error_code st_ec;
        if (it->symlink_status(st_ec).type() == fs::file_type::regular && !st_ec) {
            files.push_back(it->path());
        }
        it.increment(ec);
        if (ec) {
            cerr << "[ERR] обход: " << ec.message() << '\n';
            ++errors;
            break;
        }
    }
    sort(files.begin(), files.end());

    map<pair<dev_t, string>, pair<ino_t, fs::path>> seen;

    for (const fs::path& p : files) {
        struct stat st {};
        if (lstat(p.c_str(), &st) != 0) {
            cerr << "[ERR] lstat " << p << ": " << strerror(errno) << '\n';
            ++errors;
            continue;
        }
        if (!S_ISREG(st.st_mode)) continue;

        string hash = sha1_file(p);
        if (hash.empty()) {
            cerr << "[ERR] чтение " << p << '\n';
            ++errors;
            continue;
        }

        auto key = make_pair(st.st_dev, hash);
        auto found = seen.find(key);
        if (found == seen.end()) {
            seen.emplace(move(key), make_pair(st.st_ino, p));
        } else if (found->second.first == st.st_ino) {
            ++skipped;
        } else if (replace_with_hardlink(found->second.second, p)) {
            cout << "[LINK] " << p << " -> " << found->second.second
                 << " (" << hash << ")\n";
            ++linked;
        } else {
            ++errors;
        }
    }

    cout << "Файлов: " << files.size()
         << ", заменено: " << linked
         << ", уже ссылки: " << skipped
         << ", ошибок: " << errors << '\n';
    return errors > 0 ? 1 : 0;
}
