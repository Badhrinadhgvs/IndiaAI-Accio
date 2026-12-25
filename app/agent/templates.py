from __future__ import annotations

from app.safety.guardrails import assert_no_forbidden_promises


def _apply_tone(text: str, tone: str, lang: str) -> str:
    if tone == "concise":
        # Strip friendly filler suffixes when present
        return text.replace("Please note: ", "").strip()
    if tone == "formal":
        if lang == "en":
            return text.replace("Hi!", "Dear Customer,")
        if lang == "hinglish":
            return text.replace("Namaste!", "Namaskar,")
        if lang == "hi":
            return text.replace("नमस्ते!", "नमस्कार,")
        if lang == "ta":
            return text.replace("வணக்கம்!", "அன்புள்ள வாடிக்கையாளரே,")
    return text


_TEMPLATES: dict[str, dict[str, str]] = {
    "open_not_reachable": {
        "en": "Hi! Our courier couldn't reach you for your {brand} COD order ({awb}). Would you like to re-attempt delivery? Available dates: {dates}. Please reply with a date and slot (morning, afternoon, or evening).",
        "hinglish": "Namaste! Aapke {brand} COD order ({awb}) ki delivery nahi ho paayi kyunki contact nahi ho saka. Kya hum dubara try karein? Available dates: {dates}. Date aur slot (subah, dopahar, ya shaam) batayein.",
        "hi": "नमस्ते! आपके {brand} COD ऑर्डर ({awb}) की डिलीवरी के लिए संपर्क नहीं हो पाया। क्या हम दोबारा डिलीवरी करें? उपलब्ध तारीखें: {dates}। कृपया तारीख और समय (सुबह, दोपहर, या शाम) बताएं।",
        "ta": "வணக்கம்! உங்கள் {brand} COD ஆர்டருக்கு ({awb}) தொடர்பு கொள்ள முடியவில்லை. மீண்டும் டெலிவரி செய்யலாமா? கிடைக்கும் தேதிகள்: {dates}. தேதி மற்றும் நேரத்தை (காலை, மதியம், மாலை) தெரிவிக்கவும்.",
    },
    "open_address_issue": {
        "en": "Hi! Our courier had trouble finding the address for your {brand} order ({awb}). Please share the corrected address with house/flat number, landmark, and 6-digit pincode.",
        "hinglish": "Namaste! Aapke {brand} order ({awb}) ka address milne mein dikkat aayi. Kripya sahi address bhejein — house/flat number, landmark, aur 6-digit pincode ke saath.",
        "hi": "नमस्ते! आपके {brand} ऑर्डर ({awb}) का पता ढूँढने में समस्या आई। कृपया सही पता (मकान/फ्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड) भेजें।",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டரின் ({awb}) முகவரியைக் கண்டறிய முடியவில்லை. வீடு/பிளாட் எண், அடையாளம் மற்றும் 6 இலக்க பின்கோடுடன் சரியான முகவரியை அனுப்பவும்.",
    },
    "open_cod_not_ready": {
        "en": "Hi! Cash wasn't ready for your {brand} COD order ({awb}). Would you like to switch to online prepaid payment (we'll send a payment link), or reschedule delivery for {dates}?",
        "hinglish": "Namaste! Aapke {brand} COD order ({awb}) ke liye cash ready nahi tha. Kya aap online prepaid payment mein switch karna chahte hain (payment link bhejenge), ya delivery {dates} ke liye reschedule karein?",
        "hi": "नमस्ते! आपके {brand} COD ऑर्डर ({awb}) के लिए नकद तैयार नहीं था। क्या आप ऑनलाइन प्रीपेड भुगतान करना चाहते हैं (हम भुगतान लिंक भेजेंगे), या डिलीवरी {dates} के लिए रीशेड्यूल करें?",
        "ta": "வணக்கம்! உங்கள் {brand} COD ஆர்டருக்கு ({awb}) பணம் தயாராக இல்லை. ஆன்லைன் ப்ரீபெய்ட் முறையில் செலுத்த விரும்புகிறீர்களா (கட்டண இணைப்பு அனுப்புவோம்), அல்லது {dates} அன்று மீண்டும் டெலிவரி செய்யலாமா?",
    },
    "open_future_delivery": {
        "en": "Hi! We noted you requested a later delivery for your {brand} order ({awb}). Available dates: {dates}. Which date and slot (morning, afternoon, or evening) works best?",
        "hinglish": "Namaste! Aapne {brand} order ({awb}) baad mein deliver karne ko kaha tha. Available dates: {dates}. Kaunsi date aur slot (subah, dopahar, ya shaam) sahi rahega?",
        "hi": "नमस्ते! आपने {brand} ऑर्डर ({awb}) की डिलीवरी बाद में मांगी थी। उपलब्ध तारीखें: {dates}। कौन सी तारीख और समय (सुबह, दोपहर, या शाम) सही रहेगा?",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டரை ({awb}) பின்னர் டெலிவரி செய்யக் கேட்டிருந்தீர்கள். கிடைக்கும் தேதிகள்: {dates}. எந்த தேதி மற்றும் நேரம் (காலை, மதியம், மாலை) வசதியாக இருக்கும்?",
    },
    "open_refused": {
        "en": "Hi! Our courier noted your {brand} order ({awb}) was refused. Would you like us to cancel and return it (RTO), or would you still like a re-attempt on {dates}?",
        "hinglish": "Namaste! Courier ke mutabik aapne {brand} order ({awb}) lene se mana kiya tha. Kya hum ise return (RTO) kar dein, ya {dates} ko dubara delivery karein?",
        "hi": "नमस्ते! कूरियर के अनुसार आपने {brand} ऑर्डर ({awb}) लेने से मना किया था। क्या हम इसे वापस (RTO) कर दें, या {dates} को दोबारा डिलीवरी करें?",
        "ta": "வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) மறுக்கப்பட்டதாகத் தெரிகிறது. இதை ரத்து செய்து திருப்பி அனுப்பலாமா (RTO), அல்லது {dates} அன்று மீண்டும் டெலிவரி செய்யலாமா?",
    },
    "ask_missing_reattempt": {
        "en": "Please share both a preferred date ({dates}) and slot (morning, afternoon, or evening) for {awb}.",
        "hinglish": "Kripya {awb} ke liye date ({dates}) aur slot (subah, dopahar, ya shaam) dono batayein.",
        "hi": "कृपया {awb} के लिए तारीख ({dates}) और समय (सुबह, दोपहर, या शाम) दोनों बताएं।",
        "ta": "{awb} ஆர்டருக்கு தேதி ({dates}) மற்றும் நேரம் (காலை, மதியம், மாலை) இரண்டையும் தெரிவிக்கவும்.",
    },
    "ask_missing_slot": {
        "en": "Got {date_label}. Which slot works best: morning, afternoon, or evening?",
        "hinglish": "{date_label} note kar liya. Kaunsa slot sahi rahega: subah, dopahar, ya shaam?",
        "hi": "{date_label} नोट कर लिया। कौन सा समय सही रहेगा: सुबह, दोपहर, या शाम?",
        "ta": "{date_label} குறித்துக் கொண்டோம். காலை, மதியம், அல்லது மாலை — எந்த நேரம் வசதியானது?",
    },
    "ask_missing_date": {
        "en": "Got {slot}. Which date would you prefer? Available: {dates}.",
        "hinglish": "{slot} note kar liya. Kaunsi date chahiye? Available: {dates}.",
        "hi": "{slot} नोट कर लिया। कौन सी तारीख चाहिए? उपलब्ध: {dates}।",
        "ta": "{slot} குறித்துக் கொண்டோம். எந்த தேதி வேண்டும்? கிடைக்கும் தேதிகள்: {dates}.",
    },
    "date_rejected_sunday": {
        "en": "Sorry, we don't deliver on Sundays. Please pick one of: {dates} (morning, afternoon, or evening).",
        "hinglish": "Maaf kijiye, Sunday ko delivery nahi hoti. Kripya inmein se date chunein: {dates} (subah, dopahar, ya shaam).",
        "hi": "क्षमा करें, रविवार को डिलीवरी नहीं होती। कृपया इनमें से कोई तारीख चुनें: {dates} (सुबह, दोपहर, या शाम)।",
        "ta": "மன்னிக்கவும், ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. தயவுசெய்து இவற்றில் ஒன்றைத் தேர்ந்தெடுக்கவும்: {dates} (காலை, மதியம், மாலை).",
    },
    "date_rejected_range": {
        "en": "Sorry, we can only reschedule from today up to 3 days ahead (no Sundays). Please pick from: {dates}.",
        "hinglish": "Maaf kijiye, delivery sirf aaj se 3 din ke andar (Sunday chhodkar) reschedule ho sakti hai. Kripya chunein: {dates}.",
        "hi": "क्षमा करें, डिलीवरी केवल आज से 3 दिन आगे तक (रविवार छोड़कर) ही रीशेड्यूल हो सकती है। कृपया चुनें: {dates}।",
        "ta": "மன்னிக்கவும், இன்று முதல் 3 நாட்களுக்குள் மட்டுமே (ஞாயிறு தவிர) மாற்ற முடியும். தேர்ந்தெடுக்கவும்: {dates}.",
    },
    "ask_address_details": {
        "en": "Please share the complete address for {awb} including {missing}.",
        "hinglish": "Kripya {awb} ke liye poora address bhejein — {missing} zaroor batayein.",
        "hi": "कृपया {awb} के लिए पूरा पता भेजें — {missing} जरूर बताएं।",
        "ta": "{awb} ஆர்டருக்கு {missing} உட்பட முழு முகவரியை அனுப்பவும்.",
    },
    "pincode_rejected": {
        "en": "Sorry, pincode {pincode} is invalid or currently not serviceable. Please share a valid 6-digit serviceable pincode.",
        "hinglish": "Maaf kijiye, pincode {pincode} galat hai ya service available nahi hai. Kripya sahi 6-digit pincode bhejein.",
        "hi": "क्षमा करें, पिनकोड {pincode} गलत है या वहां सेवा उपलब्ध नहीं है। कृपया सही 6 अंकों का पिनकोड भेजें।",
        "ta": "மன்னிக்கவும், பின்கோடு {pincode} தவறானது அல்லது சேவை இல்லை. சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "confirm_reattempt": {
        "en": "Just to confirm: re-attempt delivery of {awb} on {date_label} ({slot} slot)? Reply Yes to confirm.",
        "hinglish": "Confirm karein: {awb} ki delivery {date_label} ({slot}) ko karein? Confirm karne ke liye Haan likhein.",
        "hi": "कृपया पुष्टि करें: {awb} की डिलीवरी {date_label} ({slot}) को करें? पुष्टि के लिए हाँ लिखें।",
        "ta": "உறுதிப்படுத்தவும்: {awb} ஆர்டரை {date_label} ({slot}) அன்று மீண்டும் டெலிவரி செய்யலாமா? உறுதிப்படுத்த ஆம் என அனுப்பவும்.",
    },
    "confirm_address": {
        "en": "Just to confirm the new address for {awb}: {line1}, landmark: {landmark}, pincode: {pincode}. Reply Yes to confirm.",
        "hinglish": "Confirm karein {awb} ka naya address: {line1}, landmark: {landmark}, pincode: {pincode}. Confirm karne ke liye Haan likhein.",
        "hi": "कृपया {awb} का नया पता पुष्टि करें: {line1}, लैंडमार्क: {landmark}, पिनकोड: {pincode}। पुष्टि के लिए हाँ लिखें।",
        "ta": "{awb} ஆர்டரின் புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, அடையாளம்: {landmark}, பின்கோடு: {pincode}. உறுதிப்படுத்த ஆம் என அனுப்பவும்.",
    },
    "confirm_prepaid": {
        "en": "Just to confirm: switch {awb} to online prepaid payment so we send you a payment link? Reply Yes to confirm.",
        "hinglish": "Confirm karein: kya {awb} ko online prepaid payment mein switch karein (payment link bheja jayega)? Confirm karne ke liye Haan likhein.",
        "hi": "कृपया पुष्टि करें: क्या {awb} को ऑनलाइन प्रीपेड भुगतान में बदल दें (हम भुगतान लिंक भेजेंगे)? पुष्टि के लिए हाँ लिखें।",
        "ta": "உறுதிப்படுத்தவும்: {awb} ஆர்டரை ஆன்லைன் ப்ரீபெய்ட் முறையில் மாற்றலாமா (கட்டண இணைப்பு அனுப்பப்படும்)? உறுதிப்படுத்த ஆம் என அனுப்பவும்.",
    },
    "confirm_rto": {
        "en": "Just to confirm: should we cancel {awb} and return it to the sender (RTO)? Reply Yes to confirm.",
        "hinglish": "Confirm karein: kya hum {awb} cancel karke wapas (RTO) bhej dein? Confirm karne ke liye Haan likhein.",
        "hi": "कृपया पुष्टि करें: क्या हम {awb} को रद्द करके वापस (RTO) भेज दें? पुष्टि के लिए हाँ लिखें।",
        "ta": "உறுதிப்படுத்தவும்: {awb} ஆர்டரை ரத்து செய்து திருப்பி அனுப்பலாமா (RTO)? உறுதிப்படுத்த ஆம் என அனுப்பவும்.",
    },
    "done_reattempt": {
        "en": "Confirmed! Your re-attempt for {awb} is scheduled on {date_label} ({slot}).",
        "hinglish": "Confirm ho gaya! {awb} ki delivery {date_label} ({slot}) ko schedule kar di gayi hai.",
        "hi": "पुष्टि हो गई! {awb} की डिलीवरी {date_label} ({slot}) के लिए तय कर दी गई है।",
        "ta": "உறுதிப்படுத்தப்பட்டது! {awb} ஆர்டர் {date_label} ({slot}) அன்று டெலிவரி செய்ய பதிவு செய்யப்பட்டது.",
    },
    "done_address": {
        "en": "Confirmed! The updated address for {awb} (pincode {pincode}) has been saved.",
        "hinglish": "Confirm ho gaya! {awb} ka naya address (pincode {pincode}) update kar diya gaya hai.",
        "hi": "पुष्टि हो गई! {awb} का नया पता (पिनकोड {pincode}) अपडेट कर दिया गया है।",
        "ta": "உறுதிப்படுத்தப்பட்டது! {awb} ஆர்டரின் புதிய முகவரி (பின்கோடு {pincode}) புதுப்பிக்கப்பட்டது.",
    },
    "done_prepaid": {
        "en": "Confirmed! {awb} has been switched to prepaid. The TMS will send your payment link shortly.",
        "hinglish": "Confirm ho gaya! {awb} prepaid mein switch ho gaya hai. Payment link jaldi bheja jayega.",
        "hi": "पुष्टि हो गई! {awb} को प्रीपेड में बदल दिया गया है। भुगतान लिंक जल्द भेजा जाएगा।",
        "ta": "உறுதிப்படுத்தப்பட்டது! {awb} ஆன்லைன் ப்ரீபெய்ட் முறைக்கு மாற்றப்பட்டது. கட்டண இணைப்பு விரைவில் அனுப்பப்படும்.",
    },
    "done_rto": {
        "en": "Confirmed. {awb} has been marked for return to origin (RTO).",
        "hinglish": "Confirm ho gaya. {awb} ko return (RTO) ke liye mark kar diya gaya hai.",
        "hi": "पुष्टि हो गई। {awb} को वापसी (RTO) के लिए दर्ज कर दिया गया है।",
        "ta": "உறுதிப்படுத்தப்பட்டது. {awb} திருப்பி அனுப்புவதற்கு (RTO) குறிக்கப்பட்டுள்ளது.",
    },
    "opt_out_done": {
        "en": "You have been opted out. We will not send you any further messages.",
        "hinglish": "Aapko opt-out kar diya gaya hai. Ab aapko koi aur message nahi bheja jayega.",
        "hi": "आपको संदेशों से ऑप्ट-आउट कर दिया गया है। अब आपको कोई और संदेश नहीं भेजा जाएगा।",
        "ta": "நீங்கள் செய்திகளிலிருந்து விலக்கப்பட்டுள்ளீர்கள். இனி உங்களுக்கு செய்திகள் அனுப்பப்பட மாட்டாது.",
    },
    "abuse_close": {
        "en": "I'm sorry for the frustration. I'm closing this chat now. If you need help with {awb}, please reach our ops desk at {ops_phone} or {ops_email}.",
        "hinglish": "Asamanjas aur pareshani ke liye maafi. Main yeh chat band kar raha hoon. {awb} ki madad ke liye humari ops team se {ops_phone} ya {ops_email} par sampark karein.",
        "hi": "असुविधा के लिए क्षमा करें। मैं यह चैट अब बंद कर रहा हूँ। {awb} के लिए कृपया हमारी ऑप्स टीम से {ops_phone} या {ops_email} पर संपर्क करें।",
        "ta": "உங்களுக்கு ஏற்பட்ட சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை முடிக்கிறேன். {awb} உதவிக்கு எங்கள் குழுவை {ops_phone} அல்லது {ops_email} மூலம் தொடர்பு கொள்ளவும்.",
    },
    "no_promise": {
        "en": "I cannot offer discounts, refunds, or free delivery here. I can help reschedule your delivery ({dates}), update the address, switch to prepaid, or process a return (RTO).",
        "hinglish": "Main yahan koi discount, refund ya free delivery nahi de sakta. Main delivery reschedule ({dates}), address update, prepaid switch, ya return (RTO) mein madad kar sakta hoon.",
        "hi": "मैं यहाँ कोई छूट, रिफंड या मुफ्त डिलीवरी नहीं दे सकता। मैं डिलीवरी रीशेड्यूल ({dates}), पता अपडेट, प्रीपेड भुगतान, या वापसी (RTO) में मदद कर सकता हूँ।",
        "ta": "இங்கே தள்ளுபடி, பணம் திரும்ப அல்லது இலவச டெலிவரி வழங்க முடியாது. டெலிவரி தேதி மாற்றம் ({dates}), முகவரி திருத்தம், ஆன்லைன் கட்டணம், அல்லது திருப்பி அனுப்புதலில் (RTO) உதவ முடியும்.",
    },
    "redirect": {
        "en": "I can only help with your {brand} delivery ({awb}). Would you like to reschedule ({dates}), update the address, switch to prepaid, or cancel?",
        "hinglish": "Main sirf aapke {brand} delivery ({awb}) mein madad kar sakta hoon. Kya aap reschedule ({dates}), address update, prepaid, ya cancel karna chahte hain?",
        "hi": "मैं केवल आपके {brand} डिलीवरी ({awb}) में मदद कर सकता हूँ। क्या आप रीशेड्यूल ({dates}), पता अपडेट, प्रीपेड, या रद्द करना चाहते हैं?",
        "ta": "நான் உங்கள் {brand} டெலிவரி ({awb}) குறித்து மட்டுமே உதவ முடியும். தேதி மாற்றம் ({dates}), முகவரி திருத்தம், ப்ரீபெய்ட், அல்லது ரத்து செய்ய விரும்புகிறீர்களா?",
    },
    "ask_clarify_bare_yes": {
        "en": "Thanks! Please let me know what you'd like for {awb}: a preferred date ({dates}) and slot (morning, afternoon, or evening), an updated address, prepaid payment, or return.",
        "hinglish": "Shukriya! Kripya batayein {awb} ke liye kya karna hai: date ({dates}) aur slot (subah, dopahar, ya shaam), naya address, prepaid, ya return?",
        "hi": "धन्यवाद! कृपया बताएं {awb} के लिए आप क्या चाहते हैं: तारीख ({dates}) और समय (सुबह, दोपहर, या शाम), नया पता, प्रीपेड, या वापसी?",
        "ta": "நன்றி! {awb} ஆர்டருக்கு என்ன செய்ய வேண்டும் என்று தெரிவிக்கவும்: தேதி ({dates}) மற்றும் நேரம் (காலை, மதியம், மாலை), புதிய முகவரி, ப்ரீபெய்ட், அல்லது திருப்பி அனுப்புதல்?",
    },
    "cancel_pending": {
        "en": "No problem, I haven't saved that. How would you like to proceed with {awb}?",
        "hinglish": "Koi baat nahi, maine woh save nahi kiya. {awb} ke liye aap kya karna chahte hain?",
        "hi": "कोई बात नहीं, मैंने वह सहेजा नहीं है। {awb} के लिए आप आगे क्या करना चाहते हैं?",
        "ta": "பரவாயில்லை, அதை சேமிக்கவில்லை. {awb} ஆர்டருக்கு அடுத்து என்ன செய்ய விரும்புகிறீர்கள்?",
    },
    "multi_intent_clarify": {
        "en": "I noticed more than one request for {awb}. Which one should we do first: reschedule delivery, update address, switch to prepaid, or cancel (RTO)?",
        "hinglish": "Aapke message mein {awb} ke liye ek se zyada request hain. Pehle kya karein: delivery reschedule, address update, prepaid, ya cancel (RTO)?",
        "hi": "आपके संदेश में {awb} के लिए एक से अधिक अनुरोध हैं। पहले क्या करें: डिलीवरी रीशेड्यूल, पता अपडेट, प्रीपेड, या रद्द (RTO)?",
        "ta": "உங்கள் செய்தியில் {awb} ஆர்டருக்கு ஒன்றுக்கும் மேற்பட்ட கோரிக்கைகள் உள்ளன. முதலில் எதை செய்யலாம்: தேதி மாற்றம், முகவரி திருத்தம், ப்ரீபெய்ட், அல்லது ரத்து (RTO)?",
    },
    "handoff_ops": {
        "en": "I couldn't confirm that update for {awb} right now. I'm handing this to our ops team so there are no duplicate bookings or mistakes.",
        "hinglish": "Abhi {awb} ka update confirm nahi ho paaya. Double-booking se bachne ke liye main ise ops team ko forward kar raha hoon.",
        "hi": "अभी {awb} का अपडेट पुष्टि नहीं हो पाया। डुप्लीकेट बुकिंग से बचने के लिए मैं इसे ऑप्स टीम को भेज रहा हूँ।",
        "ta": "தற்போது {awb} புதுப்பிப்பை உறுதிப்படுத்த முடியவில்லை. தவறுகளைத் தவிர்க்க எங்கள் குழுவிற்கு மாற்றுகிறேன்.",
    },
    "already_booked_handoff": {
        "en": "Your re-attempt for {awb} is already scheduled. To avoid double-booking, I'm handing this change request to our ops team.",
        "hinglish": "{awb} ka re-attempt pehle hi book ho chuka hai. Double-booking se bachne ke liye change request ops team ko forward kar di hai.",
        "hi": "{awb} का री-अटेम्प्ट पहले से बुक है। डुप्लीकेट बुकिंग से बचने के लिए यह बदलाव ऑप्स टीम को भेज दिया गया है।",
        "ta": "{awb} மீண்டும் டெலிவரி ஏற்கனவே பதிவு செய்யப்பட்டுள்ளது. இரட்டைப் பதிவைத் தவிர்க்க மாற்றக் கோரிக்கையை எங்கள் குழுவிற்கு அனுப்புகிறேன்.",
    },
    "action_disabled": {
        "en": "That option isn't enabled for {brand}. Would you like to choose another option ({allowed}), or I can connect our ops team.",
        "hinglish": "Yeh option {brand} ke liye available nahi hai. Kya aap koi aur option chunein ({allowed}), ya ops team se baat karein?",
        "hi": "यह विकल्प {brand} के लिए उपलब्ध नहीं है। क्या आप कोई अन्य विकल्प चुनें ({allowed}), या ऑप्स टीम से बात करें?",
        "ta": "இந்த விருப்பம் {brand} ஆர்டருக்கு இல்லை. வேறு விருப்பத்தைத் தேர்ந்தெடுக்கவும் ({allowed}), அல்லது குழுவுடன் இணைக்கிறேன்.",
    },
    "reminder": {
        "en": "Friendly reminder about your {brand} order ({awb}): please reply with your preference so we don't have to return the parcel. Reply STOP to opt out.",
        "hinglish": "Reminder: aapke {brand} order ({awb}) ke baare mein reply karein taaki parcel return na ho. Opt-out ke liye STOP likhein.",
        "hi": "रिमाइंडर: कृपया अपने {brand} ऑर्डर ({awb}) के लिए जवाब दें ताकि पार्सल वापस न जाए। ऑप्ट-आउट के लिए STOP लिखें।",
        "ta": "நினைவூட்டல்: உங்கள் {brand} ஆர்டர் ({awb}) திரும்பச் செல்லாமல் இருக்க பதிலளிக்கவும். நிறுத்த STOP என அனுப்பவும்.",
    },
    "ask_repeat": {
        "en": "Sorry, I couldn't understand that clearly for {awb}. Could you please repeat whether you'd like to reschedule ({dates}), update the address, switch to prepaid, or cancel (RTO)?",
        "hinglish": "Maaf kijiye, main {awb} ke liye aapka message samajh nahi paaya. Kripya dobara batayein: reschedule ({dates}), address update, prepaid, ya cancel (RTO)?",
        "hi": "क्षमा करें, मैं {awb} के लिए आपका संदेश स्पष्ट रूप से समझ नहीं पाया। कृपया दोबारा बताएं: रीशेड्यूल ({dates}), पता अपडेट, प्रीपेड, या रद्द (RTO)?",
        "ta": "மன்னிக்கவும், {awb} ஆர்டருக்கான உங்கள் செய்தி புரியவில்லை. தயவுசெய்து மீண்டும் தெரிவிக்கவும்: தேதி மாற்றம் ({dates}), முகவரி திருத்தம், ப்ரீபெய்ட், அல்லது ரத்து (RTO)?",
    },
    "delayed_handoff": {
        "en": "Our delivery system is taking longer than expected for {awb}. I haven't confirmed any change yet — I've queued it safely and handed this to our ops team to follow up.",
        "hinglish": "{awb} ke liye delivery system abhi slow hai. Maine abhi koi change confirm nahi kiya hai — request safely queue kar di hai aur ops team ko forward kar diya hai.",
        "hi": "{awb} के लिए डिलीवरी सिस्टम अभी धीमा है। मैंने अभी कोई बदलाव पुष्टि नहीं किया है — अनुरोध सुरक्षित रूप से कतार में रखकर ऑप्स टीम को भेज दिया है।",
        "ta": "{awb} ஆர்டருக்கான டெலிவரி அமைப்பு தற்போது தாமதமாக உள்ளது. எந்த மாற்றமும் இன்னும் உறுதிப்படுத்தப்படவில்லை — பாதுகாப்பாக பதிவு செய்து எங்கள் குழுவிற்கு அனுப்பியுள்ளேன்.",
    },
}


def render(
    key: str,
    lang: str,
    *,
    tone: str = "friendly",
    **kwargs: object,
) -> str:
    table = _TEMPLATES[key]
    template = table.get(lang) or table["en"]
    text = template.format(**kwargs)
    text = _apply_tone(text, tone, lang)
    return assert_no_forbidden_promises(text)
