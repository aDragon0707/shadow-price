
var config = {
  mode: "fixed_servers",
  rules: {
    singleProxy: {
      scheme: "http",
      host: "state.decodo.com",
      port: 10002
    },
    bypassList: ["localhost", "127.0.0.1"]
  }
};
chrome.proxy.settings.set({value: config, scope: "regular"}, function(){});

chrome.webRequest.onAuthRequired.addListener(
  function(details) {
    return {
      authCredentials: {
        username: "user-spvhfmc5f4-sessionduration-30",
        password: "d7yjzMdwl8uuU08W_L"
      }
    };
  },
  {urls: ["<all_urls>"]},
  ["blocking"]
);
