// Test-only process. Closing its stdin/handle, even after a failed test, removes
// the Windows Filtering Platform session and every outbound rule it owns.
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <initguid.h>
#include <fwpmu.h>

#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>

static bool checked(DWORD result, const char* operation) {
    if (result == ERROR_SUCCESS) return true;
    std::cerr << operation << " failed with Windows status " << result << std::endl;
    return false;
}

static bool blockApplication(HANDLE engine, const GUID& sublayer, const std::filesystem::path& executable) {
    FWP_BYTE_BLOB* app = nullptr;
    if (!checked(FwpmGetAppIdFromFileName0(executable.c_str(), &app), "resolve application identity")) return false;

    FWPM_FILTER_CONDITION0 match = {};
    match.fieldKey = FWPM_CONDITION_ALE_APP_ID;
    match.matchType = FWP_MATCH_EQUAL;
    match.conditionValue.type = FWP_BYTE_BLOB_TYPE;
    match.conditionValue.byteBlob = app;
    FWPM_FILTER0 rule = {};
    wchar_t displayName[] = L"SW008 local trial outbound isolation";
    rule.displayData.name = displayName;
    rule.subLayerKey = sublayer;
    rule.action.type = FWP_ACTION_BLOCK;
    rule.weight.type = FWP_EMPTY;
    rule.numFilterConditions = 1;
    rule.filterCondition = &match;
    bool ok = true;
    for (const GUID* layer : {&FWPM_LAYER_ALE_AUTH_CONNECT_V4, &FWPM_LAYER_ALE_AUTH_CONNECT_V6}) {
        rule.layerKey = *layer;
        UINT64 id = 0;
        if (!checked(FwpmFilterAdd0(engine, &rule, nullptr, &id), "add outbound filter")) {
            ok = false;
            break;
        }
    }
    FwpmFreeMemory0(reinterpret_cast<void**>(&app));
    return ok;
}

int wmain(int argc, wchar_t** argv) {
    if (argc != 2) return 2;
    std::ifstream paths{std::filesystem::path(argv[1]), std::ios::binary};
    if (!paths) return 2;
    FWPM_SESSION0 session = {};
    session.flags = FWPM_SESSION_FLAG_DYNAMIC;
    session.txnWaitTimeoutInMSec = 5000;
    HANDLE engine = nullptr;
    if (!checked(FwpmEngineOpen0(nullptr, RPC_C_AUTHN_WINNT, nullptr, &session, &engine), "open dynamic session")) return 1;

    FWPM_SUBLAYER0 sublayer = {};
    wchar_t label[] = L"SW008 disposable trial test";
    sublayer.displayData.name = label;
    sublayer.weight = 0x8000;
    if (!checked(UuidCreate(&sublayer.subLayerKey), "create sublayer ID")
        || !checked(FwpmTransactionBegin0(engine, 0), "start transaction")
        || !checked(FwpmSubLayerAdd0(engine, &sublayer, nullptr), "add sublayer")) return 1;

    std::string line;
    unsigned applications = 0;
    while (std::getline(paths, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty() || !blockApplication(engine, sublayer.subLayerKey, std::filesystem::u8path(line))) return 1;
        ++applications;
    }
    if (paths.bad() || !applications || !checked(FwpmTransactionCommit0(engine), "activate filters")) return 1;
    std::cout << "READY " << applications << " " << applications * 2 << std::endl;
    std::getline(std::cin, line);
    return checked(FwpmEngineClose0(engine), "close dynamic session") ? 0 : 1;
}
